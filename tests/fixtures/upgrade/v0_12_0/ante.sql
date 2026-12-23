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
INSERT INTO "accounts" VALUES('test','테스트','TEST','KRW','Asia/Seoul','00:00','23:59','virtual','test','gAAAAABrK9aTe3njSZdFLk_XMfU7V2tyCPV-ArHwPHjgM_aBq1J_HyYhUrQYJMG3COel9giwVNzbfMUyM6t9yeB9xNGZagGQaUlGhGQhgyPby7JvaiHbGDOZVfFV3-M26o-q3AzzggNp','{}',0.0,0.0,0.0,'active','2026-12-23T14:11:31.482711+00:00','2026-12-23T14:11:31.482711+00:00');
INSERT INTO "accounts" VALUES('up-live','up-live','KRX','KRW','Asia/Seoul','09:00','15:30','live','kis-domestic','gAAAAABrK9aTgA8cRHmGo7u4lpvmO6rn1FhczsIQuXTJvODiYdv4qV1xp2nIWNRX6e8s360DZojllVa0cX0lgNVXLXzfUjCdKlK2yL0FsTX-JawMK_mB4vMFbM0vZYfwvMJSYicKnuk2NYqHbzW6QlsA0BASgfnLwA==','{"is_paper": true}',0.0,0.0,0.0,'active','2026-12-23T14:11:31.566245+00:00','2026-12-23T14:11:31.566245+00:00');
INSERT INTO "accounts" VALUES('up-held','up-held','KRX','KRW','Asia/Seoul','09:00','15:30','live','kis-domestic','gAAAAABrK9aTaiQ654w6xWq7yqRisXwZerb7pdE140EYPnz6wn436efZG1P_kNjizb4fOp0k1-XcteODGdo8VpAl-MjCN_suIlVEs4Bq6HUTptt0QnTZARuzBuIAYzJntfPEWHSpEr8IJ5G2rtng5eNVqRGbLJuJMw==','{"is_paper": true}',0.0,0.0,0.0,'active','2026-12-23T14:11:31.566461+00:00','2026-12-23T14:11:31.566461+00:00');
INSERT INTO "accounts" VALUES('up-open','up-open','KRX','KRW','Asia/Seoul','09:00','15:30','live','kis-domestic','gAAAAABrK9aTeCY3hlfnBI76QBRyHFCwoRpasANuhlnRbSxw2xqJ2QnU0_UzXOpMQUf-I1TOxF3H4a3zYVTrCCD65MMCjVaPVFHGHrFsgASHjgFUpG2LTXXIEnHletDbzMNe5c638IMLYPWEbr8SsxxHdLklEc0CxQ==','{"is_paper": true}',0.0,0.0,0.0,'active','2026-12-23T14:11:31.566632+00:00','2026-12-23T14:11:31.566632+00:00');
INSERT INTO "accounts" VALUES('up-freq','up-freq','KRX','KRW','Asia/Seoul','09:00','15:30','live','kis-domestic','gAAAAABrK9aT8clTl1loQk0uff1uTcDeFMhq_262GeYWQKJjBiOktojBKLUqpqcOLnK-1qzaS9u1pXroi1lP532oh4mVrjT-1CtqOcc0UC35QBblohJuyETzsZOdJ4pCRq3412DQabmCVzjlf4VBrtj0Ow4yARP4kg==','{"is_paper": true}',0.0,0.0,0.0,'active','2026-12-23T14:11:31.566789+00:00','2026-12-23T14:11:31.566789+00:00');
INSERT INTO "accounts" VALUES('up-zero','up-zero','TEST','KRW','Asia/Seoul','09:00','15:30','virtual','test','gAAAAABrK9aTPpxFMaOhY4fzYaG6irthABtKC0FrtCpbnPLB5wuk7xuRsJx0hAcDf7ikrdeAsHP27xCzDfIpPfF_lYMWWZdO96OTHvCeBCGcALVs-GEoCVce7m0TrrhS4HN9lp_zjPPI','{}',0.0,0.0,0.0,'active','2026-12-23T14:11:31.566948+00:00','2026-12-23T14:11:31.566948+00:00');
INSERT INTO "accounts" VALUES('up-second','up-second','TEST','KRW','Asia/Seoul','09:00','15:30','virtual','test','gAAAAABrK9aTYotCwHuaxvasIBLvg7v2ZNOa3JaYXEaDrCxaFGYOAC8wQ0UFjXhn-uf8ASudwh4NVJv7RXJNPNLS3t9Pk2bzPOXxQYKVnLKz96DhP47CVzBzOTo-ho8N8s2YlySWY5Bx','{}',0.0,0.0,0.0,'active','2026-12-23T14:11:31.567102+00:00','2026-12-23T14:11:31.567102+00:00');
INSERT INTO "accounts" VALUES('up-cap','up-cap','TEST','KRW','Asia/Seoul','09:00','15:30','virtual','test','gAAAAABrK9aTBh8wsxGJpsOyna0dTcVXos0VI5wc16UYVEZXAZXAYyk-0bWa_xc-hOSa7rT9KABhMdo16088wWqbQGiE_ckteHFxCM2rO3WzWkxkMJsCKILlNE5GBQqDeqObIjqxcatg','{}',0.0,0.0,0.0,'active','2026-12-23T14:11:31.567256+00:00','2026-12-23T14:11:31.567256+00:00');
INSERT INTO "accounts" VALUES('up-badkey','up-badkey','TEST','KRW','Asia/Seoul','09:00','15:30','virtual','test','gAAAAABrK9aTrBpHJIp50sYqfqv_LYhUuqEB-T2fTEdIxmfqa7UvPRy0aIKVbA81anusOcayBf27PQBesvI4xQ9eXWswVTm3wZ1nQ0u0X__ZbIs8Fa1h9WTtghx4rLGSMFjWXrHn9DbR','{}',0.0,0.0,0.0,'active','2026-12-23T14:11:31.567412+00:00','2026-12-23T14:11:31.567412+00:00');
INSERT INTO "accounts" VALUES('up-unknown','up-unknown','TEST','KRW','Asia/Seoul','09:00','15:30','virtual','test','gAAAAABrK9aT4c2aSHM-DM-MbXQM3SduEgbD6Vw-1UbDMvW0xrF_3xbzxyIY8o8yNXMZM2GR-_6FL-rJEl0ZS_tES2n6aai5_8yV1rOaoxr3wIOnbu3c8L1MfrntEeSUleODXUHXSftM','{}',0.0,0.0,0.0,'active','2026-12-23T14:11:31.567565+00:00','2026-12-23T14:11:31.567565+00:00');
INSERT INTO "accounts" VALUES('up-notlist','up-notlist','TEST','KRW','Asia/Seoul','09:00','15:30','virtual','test','gAAAAABrK9aTLeJOBeT-aZ8SJVqoh4DvTTF1WOsCBMxcTJzY8vt07gjS8U9429SbH_40FLhVfScmW2ygyk3sGbrWphqMtkT4aMmzVVir55gruPjUCrZiKOsDZngnwbGekoj9_CEZ6iQM','{}',0.0,0.0,0.0,'active','2026-12-23T14:11:31.567721+00:00','2026-12-23T14:11:31.567721+00:00');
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
INSERT INTO "bot_budgets" VALUES('b-live','up-live',4000000.0,2900000.0,0.0,1500000.0,400000.0,'2026-12-23T14:11:31.609944+00:00');
INSERT INTO "bot_budgets" VALUES('b-held','up-held',1000000.0,920000.0,0.0,80000.0,0.0,'2026-12-23T14:11:31.611858+00:00');
INSERT INTO "bot_budgets" VALUES('b-open','up-open',1000000.0,900000.0,60000.0,40000.0,0.0,'2026-12-23T14:11:31.615260+00:00');
INSERT INTO "bot_budgets" VALUES('b-freq','up-freq',1000000.0,990000.0,0.0,10000.0,0.0,'2026-12-23T14:11:31.613554+00:00');
INSERT INTO "bot_budgets" VALUES('b-zero','up-zero',1000000.0,1000000.0,0.0,0.0,0.0,'2026-12-23T14:11:31.598071+00:00');
INSERT INTO "bot_budgets" VALUES('b-second','up-second',1000000.0,1000000.0,0.0,0.0,0.0,'2026-12-23T14:11:31.598739+00:00');
INSERT INTO "bot_budgets" VALUES('b-cap','up-cap',1000000.0,1000000.0,0.0,0.0,0.0,'2026-12-23T14:11:31.599378+00:00');
INSERT INTO "bot_budgets" VALUES('b-badkey','up-badkey',1000000.0,1000000.0,0.0,0.0,0.0,'2026-12-23T14:11:31.600266+00:00');
INSERT INTO "bot_budgets" VALUES('b-unknown','up-unknown',1000000.0,1000000.0,0.0,0.0,0.0,'2026-12-23T14:11:31.600923+00:00');
INSERT INTO "bot_budgets" VALUES('b-notlist','up-notlist',1000000.0,1000000.0,0.0,0.0,0.0,'2026-12-23T14:11:31.601609+00:00');
INSERT INTO "bot_budgets" VALUES('b-stopped','up-open',1000000.0,960000.0,0.0,40000.0,0.0,'2026-12-23T14:11:31.617392+00:00');
INSERT INTO "bot_budgets" VALUES('b-reused','up-cap',700000.0,700000.0,0.0,0.0,0.0,'2026-12-23T14:11:31.603878+00:00');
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
INSERT INTO "bots" VALUES('b-live','N-b-live','probe_v1.0.0','up-live','{"bot_id": "b-live", "name": "N-b-live", "strategy_id": "probe_v1.0.0", "account_id": "up-live", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "bots" VALUES('b-held','N-b-held','probe_v1.0.0','up-held','{"bot_id": "b-held", "name": "N-b-held", "strategy_id": "probe_v1.0.0", "account_id": "up-held", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "bots" VALUES('b-open','N-b-open','probe_v1.0.0','up-open','{"bot_id": "b-open", "name": "N-b-open", "strategy_id": "probe_v1.0.0", "account_id": "up-open", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "bots" VALUES('b-freq','N-b-freq','probe_v1.0.0','up-freq','{"bot_id": "b-freq", "name": "N-b-freq", "strategy_id": "probe_v1.0.0", "account_id": "up-freq", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "bots" VALUES('b-zero','N-b-zero','probe_v1.0.0','up-zero','{"bot_id": "b-zero", "name": "N-b-zero", "strategy_id": "probe_v1.0.0", "account_id": "up-zero", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "bots" VALUES('b-second','N-b-second','probe_v1.0.0','up-second','{"bot_id": "b-second", "name": "N-b-second", "strategy_id": "probe_v1.0.0", "account_id": "up-second", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "bots" VALUES('b-cap','N-b-cap','probe_v1.0.0','up-cap','{"bot_id": "b-cap", "name": "N-b-cap", "strategy_id": "probe_v1.0.0", "account_id": "up-cap", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "bots" VALUES('b-badkey','N-b-badkey','probe_v1.0.0','up-badkey','{"bot_id": "b-badkey", "name": "N-b-badkey", "strategy_id": "probe_v1.0.0", "account_id": "up-badkey", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "bots" VALUES('b-unknown','N-b-unknown','probe_v1.0.0','up-unknown','{"bot_id": "b-unknown", "name": "N-b-unknown", "strategy_id": "probe_v1.0.0", "account_id": "up-unknown", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "bots" VALUES('b-notlist','N-b-notlist','probe_v1.0.0','up-notlist','{"bot_id": "b-notlist", "name": "N-b-notlist", "strategy_id": "probe_v1.0.0", "account_id": "up-notlist", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "bots" VALUES('b-stopped','N-b-stopped','probe_v1.0.0','up-open','{"bot_id": "b-stopped", "name": "N-b-stopped", "strategy_id": "probe_v1.0.0", "account_id": "up-open", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "bots" VALUES('b-reused','N-b-reused','probe_v1.0.0','up-cap','{"bot_id": "b-reused", "name": "N-b-reused", "strategy_id": "probe_v1.0.0", "account_id": "up-cap", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'deleted','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "bots" VALUES('b-gone','N-b-gone','probe_v1.0.0','up-cap','{"bot_id": "b-gone", "name": "N-b-gone", "strategy_id": "probe_v1.0.0", "account_id": "up-cap", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'deleted','2026-12-23 14:11:31','2026-12-23 14:11:31');
CREATE TABLE dynamic_config (
    key       TEXT PRIMARY KEY,
    value     TEXT NOT NULL,
    category  TEXT NOT NULL,
    updated_at TEXT DEFAULT (datetime('now'))
);
INSERT INTO "dynamic_config" VALUES('system.log_level','"INFO"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('display.currency_position','"suffix"','display','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('system.timezone','"Asia/Seoul"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('db.path','"db/ante.db"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('db.event_log_retention_days','"30"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('runtime.pid_path','"run/ante.pid"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('runtime.socket_path','"run/ante.sock"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('parquet.base_path','"data/"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('parquet.compression','"snappy"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('eventbus.history_size','"1000"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('member.token_ttl_days','"90"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('instrument.cache_ttl_seconds','"3600"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('treasury.sync_interval_seconds','"300"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('audit.retention_days','"90"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('readiness.self_healing_interval_seconds','"60"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('readiness.self_healing_backoff_base_seconds','"5"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('readiness.self_healing_backoff_max_seconds','"60"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('readiness.self_healing_max_attempts_per_burst','"5"','system','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('rule.daily_loss_limit','"0.05"','trading','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('rule.max_exposure_percent','"0.2"','trading','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('rule.max_unrealized_loss','"0.1"','trading','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('rule.max_trades_per_hour','"10"','trading','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('rule.allowed_hours','"09:00-15:30"','trading','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('risk.max_mdd_pct','"0.1"','trading','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('risk.max_position_pct','"0.1"','trading','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('bot.default_interval_sec','"60"','trading','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('broker.commission_rate','"0.00015"','trading','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('broker.sell_tax_rate','"0.0018"','trading','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('notification.telegram_enabled','"true"','notification','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('notification.min_level','"info"','notification','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('accounts.up-live.rules','[{"type": "trading_hours", "enabled": false}, {"type": "daily_loss_limit", "enabled": true, "max_daily_loss_percent": 0.05}]','rule','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('accounts.up-held.rules','[{"type": "trading_hours", "enabled": false}, {"type": "position_size", "enabled": true, "max_position_percent": 0.1}]','rule','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('accounts.up-open.rules','[{"type": "trading_hours", "enabled": false}]','rule','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('accounts.up-freq.rules','[{"type": "trading_hours", "enabled": false}, {"type": "trade_frequency", "enabled": true, "max_trades_per_hour": 1}]','rule','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('accounts.up-zero.rules','[{"type": "position_size", "enabled": true, "max_position_percent": 0}]','rule','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('accounts.up-second.rules','[{"type": "position_size", "enabled": true, "max_position_percent": 0.5}, {"type": "position_size", "enabled": true, "max_position_percent": 0}]','rule','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('accounts.up-cap.rules','[{"type": "position_size", "enabled": true, "max_position_percent": 0.1}]','rule','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('accounts.up-badkey.rules','[{"type": "daily_loss_limit", "enabled": true, "max_loss_pct": 3.0}]','rule','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('accounts.up-unknown.rules','[{"type": "no_such_rule", "enabled": true}]','rule','2026-12-23 14:11:31');
INSERT INTO "dynamic_config" VALUES('accounts.up-notlist.rules','"[{\"type\": \"position_size\", \"max_position_percent\": 0.05}]"','rule','2026-12-23 14:11:31');
CREATE TABLE dynamic_config_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    key        TEXT NOT NULL,
    old_value  TEXT,
    new_value  TEXT NOT NULL,
    changed_by TEXT NOT NULL,
    changed_at TEXT DEFAULT (datetime('now'))
);
INSERT INTO "dynamic_config_history" VALUES(1,'accounts.up-live.rules',NULL,'[{"type": "trading_hours", "enabled": false}, {"type": "daily_loss_limit", "enabled": true, "max_daily_loss_percent": 0.05}]','fixture','2026-12-23 14:11:31');
INSERT INTO "dynamic_config_history" VALUES(2,'accounts.up-held.rules',NULL,'[{"type": "trading_hours", "enabled": false}, {"type": "position_size", "enabled": true, "max_position_percent": 0.1}]','fixture','2026-12-23 14:11:31');
INSERT INTO "dynamic_config_history" VALUES(3,'accounts.up-open.rules',NULL,'[{"type": "trading_hours", "enabled": false}]','fixture','2026-12-23 14:11:31');
INSERT INTO "dynamic_config_history" VALUES(4,'accounts.up-freq.rules',NULL,'[{"type": "trading_hours", "enabled": false}, {"type": "trade_frequency", "enabled": true, "max_trades_per_hour": 1}]','fixture','2026-12-23 14:11:31');
INSERT INTO "dynamic_config_history" VALUES(5,'accounts.up-zero.rules',NULL,'[{"type": "position_size", "enabled": true, "max_position_percent": 0}]','fixture','2026-12-23 14:11:31');
INSERT INTO "dynamic_config_history" VALUES(6,'accounts.up-second.rules',NULL,'[{"type": "position_size", "enabled": true, "max_position_percent": 0.5}, {"type": "position_size", "enabled": true, "max_position_percent": 0}]','fixture','2026-12-23 14:11:31');
INSERT INTO "dynamic_config_history" VALUES(7,'accounts.up-cap.rules',NULL,'[{"type": "position_size", "enabled": true, "max_position_percent": 0.1}]','fixture','2026-12-23 14:11:31');
INSERT INTO "dynamic_config_history" VALUES(8,'accounts.up-badkey.rules',NULL,'[{"type": "daily_loss_limit", "enabled": true, "max_loss_pct": 3.0}]','fixture','2026-12-23 14:11:31');
INSERT INTO "dynamic_config_history" VALUES(9,'accounts.up-unknown.rules',NULL,'[{"type": "no_such_rule", "enabled": true}]','fixture','2026-12-23 14:11:31');
INSERT INTO "dynamic_config_history" VALUES(10,'accounts.up-notlist.rules',NULL,'"[{\"type\": \"position_size\", \"max_position_percent\": 0.05}]"','fixture','2026-12-23 14:11:31');
CREATE TABLE event_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    timestamp   TEXT NOT NULL,
    payload     TEXT NOT NULL,
    created_at  TEXT DEFAULT (datetime('now'))
);
INSERT INTO "event_log" VALUES(1,'f7c07886-8931-48a8-9778-18bc13700d08','OrderValidatedEvent','2026-12-23T14:11:31.605116+00:00','{"event_id": "f7c07886-8931-48a8-9778-18bc13700d08", "timestamp": "2026-12-23T14:11:31.605116+00:00", "account_id": "up-live", "order_id": "o-live-1", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10, "price": 50000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(2,'3d987fdf-c687-4699-bb8c-861dc4306595','OrderApprovedEvent','2026-12-23T14:11:31.605295+00:00','{"event_id": "3d987fdf-c687-4699-bb8c-861dc4306595", "timestamp": "2026-12-23T14:11:31.605295+00:00", "account_id": "up-live", "order_id": "o-live-1", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10, "price": 50000, "order_type": "limit", "stop_price": null, "reserved_amount": "500000.0", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(3,'92d00591-9a3b-4088-b970-0933564283ce','OrderSubmittedEvent','2026-12-23T14:11:31.605385+00:00','{"event_id": "92d00591-9a3b-4088-b970-0933564283ce", "timestamp": "2026-12-23T14:11:31.605385+00:00", "account_id": "up-live", "order_id": "o-live-1", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-live-1", "symbol": "005930", "side": "buy", "quantity": 10, "order_type": "limit", "price": 50000, "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(4,'80043aa0-4874-4457-beb6-3b79060e665f','OrderFilledEvent','2026-12-23T14:11:31.606396+00:00','{"event_id": "80043aa0-4874-4457-beb6-3b79060e665f", "timestamp": "2026-12-23T14:11:31.606396+00:00", "account_id": "up-live", "order_id": "o-live-1", "broker_order_id": "B-o-live-1", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": "10.0", "price": 50000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-live-1:10.0"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(5,'04fa7263-5090-4181-bc5a-e1d65cb9bd4e','NotificationEvent','2026-12-23T14:11:31.606840+00:00','{"event_id": "04fa7263-5090-4181-bc5a-e1d65cb9bd4e", "timestamp": "2026-12-23T14:11:31.606840+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\uc218)", "message": "\ubd07 `b-live`\n\uc885\ubaa9: `005930`\n\ub9e4\uc218 10.0\uc8fc @ 50,000\uc6d0\n\ub204\uc801 10\uc8fc \u00b7 \ud3c9\ub2e8\uac00 50,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(6,'fb530fdb-ad40-4273-8492-75f9e31103e9','OrderValidatedEvent','2026-12-23T14:11:31.607056+00:00','{"event_id": "fb530fdb-ad40-4273-8492-75f9e31103e9", "timestamp": "2026-12-23T14:11:31.607056+00:00", "account_id": "up-live", "order_id": "o-live-2", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "buy", "quantity": 10, "price": 100000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(7,'60c5b35c-4e8b-4a50-ae02-cbd7175b6a4a','OrderApprovedEvent','2026-12-23T14:11:31.607196+00:00','{"event_id": "60c5b35c-4e8b-4a50-ae02-cbd7175b6a4a", "timestamp": "2026-12-23T14:11:31.607196+00:00", "account_id": "up-live", "order_id": "o-live-2", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "buy", "quantity": 10, "price": 100000, "order_type": "limit", "stop_price": null, "reserved_amount": "1000000.0", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(8,'bdaec669-914a-42c6-9af9-ae2cef9715a8','OrderSubmittedEvent','2026-12-23T14:11:31.607276+00:00','{"event_id": "bdaec669-914a-42c6-9af9-ae2cef9715a8", "timestamp": "2026-12-23T14:11:31.607276+00:00", "account_id": "up-live", "order_id": "o-live-2", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-live-2", "symbol": "000660", "side": "buy", "quantity": 10, "order_type": "limit", "price": 100000, "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(9,'f7441f14-376d-4fb4-97d4-1ebdcef28c65','OrderFilledEvent','2026-12-23T14:11:31.608136+00:00','{"event_id": "f7441f14-376d-4fb4-97d4-1ebdcef28c65", "timestamp": "2026-12-23T14:11:31.608136+00:00", "account_id": "up-live", "order_id": "o-live-2", "broker_order_id": "B-o-live-2", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "buy", "quantity": "10.0", "price": 100000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-live-2:10.0"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(10,'99d93bb4-2e32-4eab-9638-524aa55230af','NotificationEvent','2026-12-23T14:11:31.608568+00:00','{"event_id": "99d93bb4-2e32-4eab-9638-524aa55230af", "timestamp": "2026-12-23T14:11:31.608568+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\uc218)", "message": "\ubd07 `b-live`\n\uc885\ubaa9: `000660`\n\ub9e4\uc218 10.0\uc8fc @ 100,000\uc6d0\n\ub204\uc801 10\uc8fc \u00b7 \ud3c9\ub2e8\uac00 100,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(11,'5a1855a3-047c-4427-a327-04591113fb61','OrderValidatedEvent','2026-12-23T14:11:31.608773+00:00','{"event_id": "5a1855a3-047c-4427-a327-04591113fb61", "timestamp": "2026-12-23T14:11:31.608773+00:00", "account_id": "up-live", "order_id": "o-live-3", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "sell", "quantity": 10, "price": 40000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(12,'0cf89dac-99a6-4e2a-857c-5f7ce67fe0fc','OrderApprovedEvent','2026-12-23T14:11:31.608850+00:00','{"event_id": "0cf89dac-99a6-4e2a-857c-5f7ce67fe0fc", "timestamp": "2026-12-23T14:11:31.608850+00:00", "account_id": "up-live", "order_id": "o-live-3", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "sell", "quantity": 10, "price": 40000, "order_type": "limit", "stop_price": null, "reserved_amount": "0.0", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(13,'df165a0c-daf3-473e-85f0-b48484a6da99','OrderSubmittedEvent','2026-12-23T14:11:31.608930+00:00','{"event_id": "df165a0c-daf3-473e-85f0-b48484a6da99", "timestamp": "2026-12-23T14:11:31.608930+00:00", "account_id": "up-live", "order_id": "o-live-3", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-live-3", "symbol": "000660", "side": "sell", "quantity": 10, "order_type": "limit", "price": 40000, "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(14,'c30fe87b-5ae8-476d-9363-caba19722a21','OrderFilledEvent','2026-12-23T14:11:31.609773+00:00','{"event_id": "c30fe87b-5ae8-476d-9363-caba19722a21", "timestamp": "2026-12-23T14:11:31.609773+00:00", "account_id": "up-live", "order_id": "o-live-3", "broker_order_id": "B-o-live-3", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "sell", "quantity": "10.0", "price": 40000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-live-3:10.0"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(15,'9f93a337-2745-440f-84fb-8c1dc152c808','NotificationEvent','2026-12-23T14:11:31.610120+00:00','{"event_id": "9f93a337-2745-440f-84fb-8c1dc152c808", "timestamp": "2026-12-23T14:11:31.610120+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\ub3c4)", "message": "\ubd07 `b-live`\n\uc885\ubaa9: `000660`\n\ub9e4\ub3c4 10.0\uc8fc @ 40,000\uc6d0\n\uc794\uc5ec 0\uc8fc \u00b7 \ud3c9\ub2e8\uac00 0\uc6d0\n\uc2e4\ud604 \uc190\uc775 -600,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(16,'68f2e404-e000-488f-8103-1204b8d35a18','OrderValidatedEvent','2026-12-23T14:11:31.610321+00:00','{"event_id": "68f2e404-e000-488f-8103-1204b8d35a18", "timestamp": "2026-12-23T14:11:31.610321+00:00", "account_id": "up-held", "order_id": "o-held", "bot_id": "b-held", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 8, "price": 10000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(17,'0e564103-62db-44a2-9e93-1222743ed648','OrderApprovedEvent','2026-12-23T14:11:31.610458+00:00','{"event_id": "0e564103-62db-44a2-9e93-1222743ed648", "timestamp": "2026-12-23T14:11:31.610458+00:00", "account_id": "up-held", "order_id": "o-held", "bot_id": "b-held", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 8, "price": 10000, "order_type": "limit", "stop_price": null, "reserved_amount": "80000.0", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(18,'d582d29d-5908-46ed-a04a-f3c9bbc19a3b','OrderSubmittedEvent','2026-12-23T14:11:31.610545+00:00','{"event_id": "d582d29d-5908-46ed-a04a-f3c9bbc19a3b", "timestamp": "2026-12-23T14:11:31.610545+00:00", "account_id": "up-held", "order_id": "o-held", "bot_id": "b-held", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-held", "symbol": "005930", "side": "buy", "quantity": 8, "order_type": "limit", "price": 10000, "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(19,'c5aec018-584f-43b9-8999-401e17707e22','OrderFilledEvent','2026-12-23T14:11:31.611535+00:00','{"event_id": "c5aec018-584f-43b9-8999-401e17707e22", "timestamp": "2026-12-23T14:11:31.611535+00:00", "account_id": "up-held", "order_id": "o-held", "broker_order_id": "B-o-held", "bot_id": "b-held", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": "8.0", "price": 10000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-held:8.0"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(20,'d6eec0db-7548-4cd5-9dfe-a5b4739d7e00','NotificationEvent','2026-12-23T14:11:31.612066+00:00','{"event_id": "d6eec0db-7548-4cd5-9dfe-a5b4739d7e00", "timestamp": "2026-12-23T14:11:31.612066+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\uc218)", "message": "\ubd07 `b-held`\n\uc885\ubaa9: `005930`\n\ub9e4\uc218 8.0\uc8fc @ 10,000\uc6d0\n\ub204\uc801 8\uc8fc \u00b7 \ud3c9\ub2e8\uac00 10,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(21,'02849a4a-859b-4b46-a053-b34d5c699b63','OrderValidatedEvent','2026-12-23T14:11:31.612271+00:00','{"event_id": "02849a4a-859b-4b46-a053-b34d5c699b63", "timestamp": "2026-12-23T14:11:31.612271+00:00", "account_id": "up-freq", "order_id": "o-freq", "bot_id": "b-freq", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 1, "price": 10000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(22,'3162c0ce-c965-4b15-9bf6-586793581a58','OrderApprovedEvent','2026-12-23T14:11:31.612405+00:00','{"event_id": "3162c0ce-c965-4b15-9bf6-586793581a58", "timestamp": "2026-12-23T14:11:31.612405+00:00", "account_id": "up-freq", "order_id": "o-freq", "bot_id": "b-freq", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 1, "price": 10000, "order_type": "limit", "stop_price": null, "reserved_amount": "10000.0", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(23,'8d9e7b62-c05c-44f6-b40c-3ea56522944b','OrderSubmittedEvent','2026-12-23T14:11:31.612481+00:00','{"event_id": "8d9e7b62-c05c-44f6-b40c-3ea56522944b", "timestamp": "2026-12-23T14:11:31.612481+00:00", "account_id": "up-freq", "order_id": "o-freq", "bot_id": "b-freq", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-freq", "symbol": "005930", "side": "buy", "quantity": 1, "order_type": "limit", "price": 10000, "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(24,'e2e0f540-f91b-43c1-998b-6f3b23e2c37d','OrderFilledEvent','2026-12-23T14:11:31.613317+00:00','{"event_id": "e2e0f540-f91b-43c1-998b-6f3b23e2c37d", "timestamp": "2026-12-23T14:11:31.613317+00:00", "account_id": "up-freq", "order_id": "o-freq", "broker_order_id": "B-o-freq", "bot_id": "b-freq", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": "1.0", "price": 10000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-freq:1.0"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(25,'a8f98a29-d1c4-4d71-bef1-9b823230c68c','NotificationEvent','2026-12-23T14:11:31.613727+00:00','{"event_id": "a8f98a29-d1c4-4d71-bef1-9b823230c68c", "timestamp": "2026-12-23T14:11:31.613727+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\uc218)", "message": "\ubd07 `b-freq`\n\uc885\ubaa9: `005930`\n\ub9e4\uc218 1.0\uc8fc @ 10,000\uc6d0\n\ub204\uc801 1\uc8fc \u00b7 \ud3c9\ub2e8\uac00 10,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(26,'c7bf7d51-200d-4901-b536-e17f288ac916','OrderValidatedEvent','2026-12-23T14:11:31.613949+00:00','{"event_id": "c7bf7d51-200d-4901-b536-e17f288ac916", "timestamp": "2026-12-23T14:11:31.613949+00:00", "account_id": "up-open", "order_id": "o-open", "bot_id": "b-open", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10, "price": 10000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(27,'3b49bb11-9aea-4290-a460-a25a358affb0','OrderApprovedEvent','2026-12-23T14:11:31.614095+00:00','{"event_id": "3b49bb11-9aea-4290-a460-a25a358affb0", "timestamp": "2026-12-23T14:11:31.614095+00:00", "account_id": "up-open", "order_id": "o-open", "bot_id": "b-open", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10, "price": 10000, "order_type": "limit", "stop_price": null, "reserved_amount": "100000.0", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(28,'e92d1399-f10a-4a65-b80c-d3d66f7507ea','OrderSubmittedEvent','2026-12-23T14:11:31.614173+00:00','{"event_id": "e92d1399-f10a-4a65-b80c-d3d66f7507ea", "timestamp": "2026-12-23T14:11:31.614173+00:00", "account_id": "up-open", "order_id": "o-open", "bot_id": "b-open", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-open", "symbol": "005930", "side": "buy", "quantity": 10, "order_type": "limit", "price": 10000, "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(29,'f19ca4a5-7822-4a8b-a9d2-f161543decce','OrderFilledEvent','2026-12-23T14:11:31.615019+00:00','{"event_id": "f19ca4a5-7822-4a8b-a9d2-f161543decce", "timestamp": "2026-12-23T14:11:31.615019+00:00", "account_id": "up-open", "order_id": "o-open", "broker_order_id": "B-o-open", "bot_id": "b-open", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": "4.0", "price": 10000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-open:4.0"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(30,'fd9461f2-7e77-4032-a9fc-5bd7699a6118','NotificationEvent','2026-12-23T14:11:31.615434+00:00','{"event_id": "fd9461f2-7e77-4032-a9fc-5bd7699a6118", "timestamp": "2026-12-23T14:11:31.615434+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\uc218)", "message": "\ubd07 `b-open`\n\uc885\ubaa9: `005930`\n\ub9e4\uc218 4.0\uc8fc @ 10,000\uc6d0\n\ub204\uc801 4\uc8fc \u00b7 \ud3c9\ub2e8\uac00 10,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(31,'2243b9d8-5b5d-4ccd-bcae-0cb8e43d2ba2','OrderValidatedEvent','2026-12-23T14:11:31.615633+00:00','{"event_id": "2243b9d8-5b5d-4ccd-bcae-0cb8e43d2ba2", "timestamp": "2026-12-23T14:11:31.615633+00:00", "account_id": "up-open", "order_id": "o-stopped", "bot_id": "b-stopped", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10, "price": 10000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(32,'a54bc07f-eb49-483b-be58-259e894a3e51','OrderApprovedEvent','2026-12-23T14:11:31.615767+00:00','{"event_id": "a54bc07f-eb49-483b-be58-259e894a3e51", "timestamp": "2026-12-23T14:11:31.615767+00:00", "account_id": "up-open", "order_id": "o-stopped", "bot_id": "b-stopped", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10, "price": 10000, "order_type": "limit", "stop_price": null, "reserved_amount": "100000.0", "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(33,'e8548d61-6469-4819-ba17-6a01c64d15d6','OrderSubmittedEvent','2026-12-23T14:11:31.615844+00:00','{"event_id": "e8548d61-6469-4819-ba17-6a01c64d15d6", "timestamp": "2026-12-23T14:11:31.615844+00:00", "account_id": "up-open", "order_id": "o-stopped", "bot_id": "b-stopped", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-stopped", "symbol": "005930", "side": "buy", "quantity": 10, "order_type": "limit", "price": 10000, "exchange": "KRX"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(34,'5a14363f-a648-4a84-a574-4f5e452953c2','OrderFilledEvent','2026-12-23T14:11:31.616697+00:00','{"event_id": "5a14363f-a648-4a84-a574-4f5e452953c2", "timestamp": "2026-12-23T14:11:31.616697+00:00", "account_id": "up-open", "order_id": "o-stopped", "broker_order_id": "B-o-stopped", "bot_id": "b-stopped", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": "4.0", "price": 10000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-stopped:4.0"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(35,'11c7c988-900e-42ed-9f9f-b5fff9cad26b','NotificationEvent','2026-12-23T14:11:31.617114+00:00','{"event_id": "11c7c988-900e-42ed-9f9f-b5fff9cad26b", "timestamp": "2026-12-23T14:11:31.617114+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\uc218)", "message": "\ubd07 `b-stopped`\n\uc885\ubaa9: `005930`\n\ub9e4\uc218 4.0\uc8fc @ 10,000\uc6d0\n\ub204\uc801 4\uc8fc \u00b7 \ud3c9\ub2e8\uac00 10,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(36,'2d822419-e8f6-402f-aab8-13bc27568c81','BotStoppedEvent','2026-12-23T14:11:31.617318+00:00','{"event_id": "2d822419-e8f6-402f-aab8-13bc27568c81", "timestamp": "2026-12-23T14:11:31.617318+00:00", "account_id": "up-open", "bot_id": "b-stopped"}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(37,'1faa6e7f-a64f-4557-bf91-c9e7d0986238','NotificationEvent','2026-12-23T14:11:31.617527+00:00','{"event_id": "1faa6e7f-a64f-4557-bf91-c9e7d0986238", "timestamp": "2026-12-23T14:11:31.617527+00:00", "level": "info", "title": "\ubd07 \uc911\uc9c0", "message": "\ubd07 `b-stopped` \uc911\uc9c0 \uc644\ub8cc", "category": "bot", "buttons": null}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(38,'2a4e30ed-fa71-4e6b-8be0-bdf1e99c94f9','ConfigChangedEvent','2026-12-23T14:11:31.617894+00:00','{"event_id": "2a4e30ed-fa71-4e6b-8be0-bdf1e99c94f9", "timestamp": "2026-12-23T14:11:31.617894+00:00", "category": "rule", "key": "accounts.up-live.rules", "old_value": "", "new_value": "[{\"type\": \"trading_hours\", \"enabled\": false}, {\"type\": \"daily_loss_limit\", \"enabled\": true, \"max_daily_loss_percent\": 0.05}]", "changed_by": ""}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(39,'96ca9dc3-dd4d-4817-8e52-b1346965219c','ConfigChangedEvent','2026-12-23T14:11:31.618227+00:00','{"event_id": "96ca9dc3-dd4d-4817-8e52-b1346965219c", "timestamp": "2026-12-23T14:11:31.618227+00:00", "category": "rule", "key": "accounts.up-held.rules", "old_value": "", "new_value": "[{\"type\": \"trading_hours\", \"enabled\": false}, {\"type\": \"position_size\", \"enabled\": true, \"max_position_percent\": 0.1}]", "changed_by": ""}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(40,'ac809287-da76-41bb-966a-e58cfb141cdc','ConfigChangedEvent','2026-12-23T14:11:31.618530+00:00','{"event_id": "ac809287-da76-41bb-966a-e58cfb141cdc", "timestamp": "2026-12-23T14:11:31.618530+00:00", "category": "rule", "key": "accounts.up-open.rules", "old_value": "", "new_value": "[{\"type\": \"trading_hours\", \"enabled\": false}]", "changed_by": ""}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(41,'bb327ea9-15ed-40e9-b3f7-df7384631374','ConfigChangedEvent','2026-12-23T14:11:31.618848+00:00','{"event_id": "bb327ea9-15ed-40e9-b3f7-df7384631374", "timestamp": "2026-12-23T14:11:31.618848+00:00", "category": "rule", "key": "accounts.up-freq.rules", "old_value": "", "new_value": "[{\"type\": \"trading_hours\", \"enabled\": false}, {\"type\": \"trade_frequency\", \"enabled\": true, \"max_trades_per_hour\": 1}]", "changed_by": ""}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(42,'e2671963-1aa7-400f-b2bb-e2e6e1fd8350','ConfigChangedEvent','2026-12-23T14:11:31.619147+00:00','{"event_id": "e2671963-1aa7-400f-b2bb-e2e6e1fd8350", "timestamp": "2026-12-23T14:11:31.619147+00:00", "category": "rule", "key": "accounts.up-zero.rules", "old_value": "", "new_value": "[{\"type\": \"position_size\", \"enabled\": true, \"max_position_percent\": 0}]", "changed_by": ""}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(43,'4020bce0-92f6-4765-b2af-084d69ecc388','ConfigChangedEvent','2026-12-23T14:11:31.619455+00:00','{"event_id": "4020bce0-92f6-4765-b2af-084d69ecc388", "timestamp": "2026-12-23T14:11:31.619455+00:00", "category": "rule", "key": "accounts.up-second.rules", "old_value": "", "new_value": "[{\"type\": \"position_size\", \"enabled\": true, \"max_position_percent\": 0.5}, {\"type\": \"position_size\", \"enabled\": true, \"max_position_percent\": 0}]", "changed_by": ""}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(44,'fe1a062b-12d7-41b8-b8ae-214dc13311c3','ConfigChangedEvent','2026-12-23T14:11:31.619848+00:00','{"event_id": "fe1a062b-12d7-41b8-b8ae-214dc13311c3", "timestamp": "2026-12-23T14:11:31.619848+00:00", "category": "rule", "key": "accounts.up-cap.rules", "old_value": "", "new_value": "[{\"type\": \"position_size\", \"enabled\": true, \"max_position_percent\": 0.1}]", "changed_by": ""}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(45,'2617660a-2423-4799-ab19-00668ad424db','ConfigChangedEvent','2026-12-23T14:11:31.620202+00:00','{"event_id": "2617660a-2423-4799-ab19-00668ad424db", "timestamp": "2026-12-23T14:11:31.620202+00:00", "category": "rule", "key": "accounts.up-badkey.rules", "old_value": "", "new_value": "[{\"type\": \"daily_loss_limit\", \"enabled\": true, \"max_loss_pct\": 3.0}]", "changed_by": ""}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(46,'1eca6085-b7e7-4e25-930c-6491df824d4d','ConfigChangedEvent','2026-12-23T14:11:31.620620+00:00','{"event_id": "1eca6085-b7e7-4e25-930c-6491df824d4d", "timestamp": "2026-12-23T14:11:31.620620+00:00", "category": "rule", "key": "accounts.up-unknown.rules", "old_value": "", "new_value": "[{\"type\": \"no_such_rule\", \"enabled\": true}]", "changed_by": ""}','2026-12-23 14:11:31');
INSERT INTO "event_log" VALUES(47,'538df16d-cb33-4770-b481-f0451c47d6d4','ConfigChangedEvent','2026-12-23T14:11:31.620947+00:00','{"event_id": "538df16d-cb33-4770-b481-f0451c47d6d4", "timestamp": "2026-12-23T14:11:31.620947+00:00", "category": "rule", "key": "accounts.up-notlist.rules", "old_value": "", "new_value": "\"[{\\\"type\\\": \\\"position_size\\\", \\\"max_position_percent\\\": 0.05}]\"", "changed_by": ""}','2026-12-23 14:11:31');
CREATE TABLE fill_outbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fill_dedup_key  TEXT NOT NULL UNIQUE,
    payload         TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    published       INTEGER NOT NULL DEFAULT 0,
    published_at    TEXT
);
INSERT INTO "fill_outbox" VALUES(1,'o-live-1:10.0','{"account_id": "up-live", "order_id": "o-live-1", "broker_order_id": "B-o-live-1", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10.0, "price": 50000, "order_type": "limit", "fill_dedup_key": "o-live-1:10.0"}','2026-12-23 14:11:31',1,'2026-12-23 14:11:31');
INSERT INTO "fill_outbox" VALUES(2,'o-live-2:10.0','{"account_id": "up-live", "order_id": "o-live-2", "broker_order_id": "B-o-live-2", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "buy", "quantity": 10.0, "price": 100000, "order_type": "limit", "fill_dedup_key": "o-live-2:10.0"}','2026-12-23 14:11:31',1,'2026-12-23 14:11:31');
INSERT INTO "fill_outbox" VALUES(3,'o-live-3:10.0','{"account_id": "up-live", "order_id": "o-live-3", "broker_order_id": "B-o-live-3", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "sell", "quantity": 10.0, "price": 40000, "order_type": "limit", "fill_dedup_key": "o-live-3:10.0"}','2026-12-23 14:11:31',1,'2026-12-23 14:11:31');
INSERT INTO "fill_outbox" VALUES(4,'o-held:8.0','{"account_id": "up-held", "order_id": "o-held", "broker_order_id": "B-o-held", "bot_id": "b-held", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 8.0, "price": 10000, "order_type": "limit", "fill_dedup_key": "o-held:8.0"}','2026-12-23 14:11:31',1,'2026-12-23 14:11:31');
INSERT INTO "fill_outbox" VALUES(5,'o-freq:1.0','{"account_id": "up-freq", "order_id": "o-freq", "broker_order_id": "B-o-freq", "bot_id": "b-freq", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 1.0, "price": 10000, "order_type": "limit", "fill_dedup_key": "o-freq:1.0"}','2026-12-23 14:11:31',1,'2026-12-23 14:11:31');
INSERT INTO "fill_outbox" VALUES(6,'o-open:4.0','{"account_id": "up-open", "order_id": "o-open", "broker_order_id": "B-o-open", "bot_id": "b-open", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 4.0, "price": 10000, "order_type": "limit", "fill_dedup_key": "o-open:4.0"}','2026-12-23 14:11:31',1,'2026-12-23 14:11:31');
INSERT INTO "fill_outbox" VALUES(7,'o-stopped:4.0','{"account_id": "up-open", "order_id": "o-stopped", "broker_order_id": "B-o-stopped", "bot_id": "b-stopped", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 4.0, "price": 10000, "order_type": "limit", "fill_dedup_key": "o-stopped:4.0"}','2026-12-23 14:11:31',1,'2026-12-23 14:11:31');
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
INSERT INTO "members" VALUES('owner','human','master','default','Owner','🐧','active','[]','b7abb3ab1c3add4735dc79fc9aa47fa9d456e361860415ec722791fe5dbc28ea','d162f8596361d89354c00508cdce400d8708a67c936c65786bfc051c3f4e893e:e97abfee0adc228da609f3f7259b87adeb5c2849829246aeac757a2f7efc6402','27a3f26e14b14985493ab2c2a985fc7e2136bb2850060c99f34577d6b5d0b9e1:8fb780b1a3894467c0b4f93f933f2fcc80b756fcb2792fee89b8a8f3a95ebdd1','2026-12-23 14:11:31','system','','','','2027-03-23 14:11:31');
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
INSERT INTO "order_tracker" VALUES('o-live-1','up-live','b-live','probe_v1.0.0','B-o-live-1','005930','buy','limit',10.0,50000.0,10.0,50000.0,'filled','2026-12-23T14:11:31.605385+00:00','20261223','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "order_tracker" VALUES('o-live-2','up-live','b-live','probe_v1.0.0','B-o-live-2','000660','buy','limit',10.0,100000.0,10.0,100000.0,'filled','2026-12-23T14:11:31.607276+00:00','20261223','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "order_tracker" VALUES('o-live-3','up-live','b-live','probe_v1.0.0','B-o-live-3','000660','sell','limit',10.0,40000.0,10.0,40000.0,'filled','2026-12-23T14:11:31.608930+00:00','20261223','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "order_tracker" VALUES('o-held','up-held','b-held','probe_v1.0.0','B-o-held','005930','buy','limit',8.0,10000.0,8.0,10000.0,'filled','2026-12-23T14:11:31.610545+00:00','20261223','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "order_tracker" VALUES('o-freq','up-freq','b-freq','probe_v1.0.0','B-o-freq','005930','buy','limit',1.0,10000.0,1.0,10000.0,'filled','2026-12-23T14:11:31.612481+00:00','20261223','2026-12-23 14:11:31','2026-12-23 14:11:31');
INSERT INTO "order_tracker" VALUES('o-open','up-open','b-open','probe_v1.0.0','B-o-open','005930','buy','limit',10.0,10000.0,4.0,10000.0,'partially_filled','2026-12-23T14:11:31.614173+00:00','20261223','2026-12-23 14:11:31',NULL);
INSERT INTO "order_tracker" VALUES('o-stopped','up-open','b-stopped','probe_v1.0.0','B-o-stopped','005930','buy','limit',10.0,10000.0,4.0,10000.0,'partially_filled','2026-12-23T14:11:31.615844+00:00','20261223','2026-12-23 14:11:31',NULL);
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
INSERT INTO "position_history" VALUES(1,'b-live','005930','buy',10.0,50000.0,0.0,'2026-12-23T14:11:31.605965+00:00','2026-12-23 14:11:31','up-live','KRX','b0731e45-d537-47e6-9b76-3a3f7d5a9705');
INSERT INTO "position_history" VALUES(2,'b-live','000660','buy',10.0,100000.0,0.0,'2026-12-23T14:11:31.607771+00:00','2026-12-23 14:11:31','up-live','KRX','e01b2d0e-9c60-4ce1-9a93-3d8116ae2efe');
INSERT INTO "position_history" VALUES(3,'b-live','000660','sell',10.0,40000.0,-600000.0,'2026-12-23T14:11:31.609413+00:00','2026-12-23 14:11:31','up-live','KRX','1ff1b6c7-f930-413e-a4e7-494b9b31fb99');
INSERT INTO "position_history" VALUES(4,'b-held','005930','buy',8.0,10000.0,0.0,'2026-12-23T14:11:31.611055+00:00','2026-12-23 14:11:31','up-held','KRX','53aa3511-622f-4d09-b161-ba4291acea83');
INSERT INTO "position_history" VALUES(5,'b-freq','005930','buy',1.0,10000.0,0.0,'2026-12-23T14:11:31.612962+00:00','2026-12-23 14:11:31','up-freq','KRX','f25f22c0-989f-41ca-b3c0-e690a18b12f5');
INSERT INTO "position_history" VALUES(6,'b-open','005930','buy',4.0,10000.0,0.0,'2026-12-23T14:11:31.614657+00:00','2026-12-23 14:11:31','up-open','KRX','8ddb78c7-862c-4e36-9739-18498e9a5867');
INSERT INTO "position_history" VALUES(7,'b-stopped','005930','buy',4.0,10000.0,0.0,'2026-12-23T14:11:31.616339+00:00','2026-12-23 14:11:31','up-open','KRX','19f3fd23-b59f-46f0-afd7-05051b84104c');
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
INSERT INTO "positions" VALUES('b-live','005930',10.0,50000.0,0.0,'2026-12-23 14:11:31','up-live');
INSERT INTO "positions" VALUES('b-live','000660',0.0,0.0,-600000.0,'2026-12-23 14:11:31','up-live');
INSERT INTO "positions" VALUES('b-held','005930',8.0,10000.0,0.0,'2026-12-23 14:11:31','up-held');
INSERT INTO "positions" VALUES('b-freq','005930',1.0,10000.0,0.0,'2026-12-23 14:11:31','up-freq');
INSERT INTO "positions" VALUES('b-open','005930',4.0,10000.0,0.0,'2026-12-23 14:11:31','up-open');
INSERT INTO "positions" VALUES('b-stopped','005930',4.0,10000.0,0.0,'2026-12-23 14:11:31','up-open');
CREATE TABLE schema_version (  seq INTEGER PRIMARY KEY,  version TEXT NOT NULL,  applied_at TEXT NOT NULL DEFAULT (datetime('now')));
INSERT INTO "schema_version" VALUES(1,'0.7.0','2026-12-23 14:11:31');
INSERT INTO "schema_version" VALUES(2,'0.7.0','2026-12-23 14:11:31');
INSERT INTO "schema_version" VALUES(3,'0.8.0','2026-12-23 14:11:31');
INSERT INTO "schema_version" VALUES(4,'0.8.0','2026-12-23 14:11:31');
INSERT INTO "schema_version" VALUES(5,'0.10.1','2026-12-23 14:11:31');
INSERT INTO "schema_version" VALUES(6,'0.11.0','2026-12-23 14:11:31');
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
INSERT INTO "strategies" VALUES('probe_v1.0.0','probe','1.0.0','@ROOT@/probe.py','registered','2026-12-23T14:11:31.594350+00:00','upgrade probe','agent','agent','[]','','[]');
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
INSERT INTO "trades" VALUES('b0731e45-d537-47e6-9b76-3a3f7d5a9705','b-live','probe_v1.0.0','005930','buy',10.0,50000.0,'filled','limit','',0.0,'2026-12-23T14:11:31.605965+00:00','o-live-1','2026-12-23 14:11:31','up-live','KRW','KRX');
INSERT INTO "trades" VALUES('e01b2d0e-9c60-4ce1-9a93-3d8116ae2efe','b-live','probe_v1.0.0','000660','buy',10.0,100000.0,'filled','limit','',0.0,'2026-12-23T14:11:31.607771+00:00','o-live-2','2026-12-23 14:11:31','up-live','KRW','KRX');
INSERT INTO "trades" VALUES('1ff1b6c7-f930-413e-a4e7-494b9b31fb99','b-live','probe_v1.0.0','000660','sell',10.0,40000.0,'filled','limit','',0.0,'2026-12-23T14:11:31.609413+00:00','o-live-3','2026-12-23 14:11:31','up-live','KRW','KRX');
INSERT INTO "trades" VALUES('53aa3511-622f-4d09-b161-ba4291acea83','b-held','probe_v1.0.0','005930','buy',8.0,10000.0,'filled','limit','',0.0,'2026-12-23T14:11:31.611055+00:00','o-held','2026-12-23 14:11:31','up-held','KRW','KRX');
INSERT INTO "trades" VALUES('f25f22c0-989f-41ca-b3c0-e690a18b12f5','b-freq','probe_v1.0.0','005930','buy',1.0,10000.0,'filled','limit','',0.0,'2026-12-23T14:11:31.612962+00:00','o-freq','2026-12-23 14:11:31','up-freq','KRW','KRX');
INSERT INTO "trades" VALUES('8ddb78c7-862c-4e36-9739-18498e9a5867','b-open','probe_v1.0.0','005930','buy',4.0,10000.0,'filled','limit','',0.0,'2026-12-23T14:11:31.614657+00:00','o-open','2026-12-23 14:11:31','up-open','KRW','KRX');
INSERT INTO "trades" VALUES('19f3fd23-b59f-46f0-afd7-05051b84104c','b-stopped','probe_v1.0.0','005930','buy',4.0,10000.0,'filled','limit','',0.0,'2026-12-23T14:11:31.616339+00:00','o-stopped','2026-12-23 14:11:31','up-open','KRW','KRX');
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
INSERT INTO "treasury_daily_snapshots" VALUES('up-live','2026-12-22',6000000.0,0.0,0.0,6000000.0,10000000.0,4000000.0,1,0.0,0.0,0.0,0.0,'2026-12-23 14:11:31');
CREATE TABLE treasury_fill_dedup (
    fill_dedup_key TEXT PRIMARY KEY,
    bot_id         TEXT,
    account_id     TEXT,
    processed_at   TEXT DEFAULT (datetime('now'))
);
INSERT INTO "treasury_fill_dedup" VALUES('o-live-1:10.0','b-live','up-live','2026-12-23 14:11:31');
INSERT INTO "treasury_fill_dedup" VALUES('o-live-2:10.0','b-live','up-live','2026-12-23 14:11:31');
INSERT INTO "treasury_fill_dedup" VALUES('o-live-3:10.0','b-live','up-live','2026-12-23 14:11:31');
INSERT INTO "treasury_fill_dedup" VALUES('o-held:8.0','b-held','up-held','2026-12-23 14:11:31');
INSERT INTO "treasury_fill_dedup" VALUES('o-freq:1.0','b-freq','up-freq','2026-12-23 14:11:31');
INSERT INTO "treasury_fill_dedup" VALUES('o-open:4.0','b-open','up-open','2026-12-23 14:11:31');
INSERT INTO "treasury_fill_dedup" VALUES('o-stopped:4.0','b-stopped','up-open','2026-12-23 14:11:31');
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
INSERT INTO "treasury_state" VALUES('up-open',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-freq',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-zero',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-second',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-cap',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-badkey',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-unknown',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-notlist',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
CREATE TABLE treasury_transactions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id           TEXT,
    account_id       TEXT NOT NULL,
    transaction_type TEXT NOT NULL,
    amount           REAL NOT NULL,
    description      TEXT DEFAULT '',
    created_at       TEXT DEFAULT (datetime('now'))
);
INSERT INTO "treasury_transactions" VALUES(1,'b-live','up-live','allocate',4000000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(2,'b-held','up-held','allocate',1000000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(3,'b-open','up-open','allocate',1000000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(4,'b-freq','up-freq','allocate',1000000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(5,'b-zero','up-zero','allocate',1000000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(6,'b-second','up-second','allocate',1000000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(7,'b-cap','up-cap','allocate',1000000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(8,'b-badkey','up-badkey','allocate',1000000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(9,'b-unknown','up-unknown','allocate',1000000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(10,'b-notlist','up-notlist','allocate',1000000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(11,'b-stopped','up-open','allocate',1000000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(12,'b-reused','up-cap','allocate',500000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(13,'b-reused','up-cap','release',500000.0,'봇 삭제에 의한 예산 전액 환수','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(14,'b-reused','up-cap','allocate',700000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(15,'b-gone','up-cap','allocate',300000.0,'','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(16,'b-gone','up-cap','release',300000.0,'봇 삭제에 의한 예산 전액 환수','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(17,'b-live','up-live','fill',500000.0,'buy 005930 10.0 @ 50,000','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(18,'b-live','up-live','fill',1000000.0,'buy 000660 10.0 @ 100,000','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(19,'b-live','up-live','fill',400000.0,'sell 000660 10.0 @ 40,000','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(20,'b-held','up-held','fill',80000.0,'buy 005930 8.0 @ 10,000','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(21,'b-freq','up-freq','fill',10000.0,'buy 005930 1.0 @ 10,000','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(22,'b-open','up-open','fill',40000.0,'buy 005930 4.0 @ 10,000','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(23,'b-stopped','up-open','fill',40000.0,'buy 005930 4.0 @ 10,000','2026-12-23 14:11:31');
INSERT INTO "treasury_transactions" VALUES(24,'b-stopped','up-open','bot_stopped_release',60000.0,'1건 예약 해제','2026-12-23 14:11:31');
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
INSERT INTO "sqlite_sequence" VALUES('treasury_transactions',24);
INSERT INTO "sqlite_sequence" VALUES('event_log',47);
INSERT INTO "sqlite_sequence" VALUES('position_history',7);
INSERT INTO "sqlite_sequence" VALUES('fill_outbox',7);
INSERT INTO "sqlite_sequence" VALUES('dynamic_config_history',10);
COMMIT;
