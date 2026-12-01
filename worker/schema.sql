-- TraceTogether Cloudflare D1 (SQLite) Schema
CREATE TABLE IF NOT EXISTS members (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    account_label TEXT NOT NULL DEFAULT 'default',
    notes TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS machines (
    machine_id TEXT PRIMARY KEY,
    member_id TEXT NOT NULL,
    hostname TEXT NOT NULL DEFAULT '',
    os_platform TEXT NOT NULL DEFAULT '',
    account_label TEXT NOT NULL DEFAULT 'default',
    source_mode TEXT NOT NULL DEFAULT '',
    agent_version TEXT NOT NULL DEFAULT '',
    last_seen_at INTEGER NOT NULL,
    last_sync_logs INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_machines_member ON machines(member_id);
CREATE INDEX IF NOT EXISTS idx_machines_account ON machines(account_label);

CREATE TABLE IF NOT EXISTS request_logs (
    machine_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    account_label TEXT NOT NULL DEFAULT 'default',
    app_type TEXT NOT NULL DEFAULT 'agy',
    provider_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT 'unknown',
    request_model TEXT,
    canonical_model TEXT NOT NULL DEFAULT 'unknown',
    display_model TEXT NOT NULL DEFAULT 'Unknown',
    price_tier TEXT NOT NULL DEFAULT '未匹配',
    model_group TEXT NOT NULL DEFAULT 'other',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    real_total_tokens INTEGER NOT NULL DEFAULT 0,
    total_cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    first_token_ms INTEGER,
    status_code INTEGER NOT NULL DEFAULT 200,
    session_id TEXT,
    created_at INTEGER NOT NULL,
    data_source TEXT NOT NULL DEFAULT 'agy_session',
    ingested_at INTEGER NOT NULL,
    PRIMARY KEY (machine_id, request_id)
);

CREATE INDEX IF NOT EXISTS idx_logs_created ON request_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_app_created ON request_logs(app_type, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_app_acct_created ON request_logs(app_type, account_label, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_member_created ON request_logs(member_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_account_group ON request_logs(account_label, model_group, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_reconcile ON request_logs(app_type, model_group, account_label, created_at);
CREATE INDEX IF NOT EXISTS idx_logs_canonical ON request_logs(canonical_model, created_at DESC);

CREATE TABLE IF NOT EXISTS daily_rollups (
    machine_id TEXT NOT NULL,
    date TEXT NOT NULL,
    app_type TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    model TEXT NOT NULL,
    request_model TEXT NOT NULL DEFAULT '',
    pricing_model TEXT NOT NULL DEFAULT '',
    member_id TEXT NOT NULL,
    account_label TEXT NOT NULL DEFAULT 'default',
    canonical_model TEXT NOT NULL DEFAULT 'unknown',
    display_model TEXT NOT NULL DEFAULT 'Unknown',
    price_tier TEXT NOT NULL DEFAULT '未匹配',
    model_group TEXT NOT NULL DEFAULT 'other',
    request_count INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    real_total_tokens INTEGER NOT NULL DEFAULT 0,
    total_cost_usd REAL NOT NULL DEFAULT 0.0,
    avg_latency_ms INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (machine_id, date, app_type, provider_id, model, request_model, pricing_model)
);

CREATE INDEX IF NOT EXISTS idx_rollups_member_date ON daily_rollups(member_id, date);
CREATE INDEX IF NOT EXISTS idx_rollups_app_date ON daily_rollups(app_type, date);

CREATE TABLE IF NOT EXISTS quota_checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_label TEXT NOT NULL DEFAULT 'default',
    bucket TEXT NOT NULL CHECK (bucket IN ('gemini_5h', 'gemini_weekly', 'third_party_5h', 'third_party_weekly')),
    remaining_pct REAL NOT NULL CHECK (remaining_pct >= 0.0 AND remaining_pct <= 100.0),
    observed_at INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_checkpoints_acct_bucket_time
    ON quota_checkpoints(account_label, bucket, observed_at ASC);

CREATE TABLE IF NOT EXISTS hourly_stats (
    hour_ts INTEGER NOT NULL,
    app_type TEXT NOT NULL,
    account_label TEXT NOT NULL,
    member_id TEXT NOT NULL,
    canonical_model TEXT NOT NULL,
    display_model TEXT NOT NULL,
    price_tier TEXT NOT NULL,
    model_group TEXT NOT NULL,
    request_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    real_total_tokens INTEGER NOT NULL DEFAULT 0,
    total_cost_usd REAL NOT NULL DEFAULT 0.0,
    last_active_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour_ts, app_type, account_label, member_id, canonical_model)
);

CREATE INDEX IF NOT EXISTS idx_hourly_app_hour ON hourly_stats(app_type, hour_ts);

CREATE TABLE IF NOT EXISTS response_cache (
    cache_key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
