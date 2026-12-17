-- SSM (Simple Sales Management) — PostgreSQL Schema
-- Idempotent DDL: executed automatically on first connection by db.py,
-- and also runnable manually via psql ($DATABASE_URL).

CREATE TABLE IF NOT EXISTS users (
    id            SERIAL PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS user_settings (
    user_id          INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    preferred_locale TEXT NOT NULL DEFAULT 'auto',
    theme_mode       TEXT NOT NULL DEFAULT 'auto',
    setup_done       BOOLEAN NOT NULL DEFAULT FALSE,
    extra            JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS businesses (
    user_id      INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    name         TEXT NOT NULL DEFAULT '',
    phone        TEXT NOT NULL DEFAULT '',
    addr1        TEXT NOT NULL DEFAULT '',
    tax_id       TEXT NOT NULL DEFAULT '',
    logo_dataurl TEXT NOT NULL DEFAULT '',
    extra        JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS clients (
    user_id            INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code               TEXT NOT NULL,
    name               TEXT NOT NULL DEFAULT '',
    address            TEXT NOT NULL DEFAULT '',
    contact            TEXT NOT NULL DEFAULT '',
    client_description TEXT NOT NULL DEFAULT '',
    sales_count        INTEGER NOT NULL DEFAULT 0,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, code)
);

CREATE INDEX IF NOT EXISTS idx_clients_user_created
    ON clients (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS sales (
    user_id            INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    id                 INTEGER NOT NULL,
    code               TEXT NOT NULL DEFAULT '',
    name               TEXT NOT NULL DEFAULT '',
    address            TEXT NOT NULL DEFAULT '',
    contact            TEXT NOT NULL DEFAULT '',
    client_description TEXT NOT NULL DEFAULT '',
    product            TEXT NOT NULL DEFAULT '',
    sale_description   TEXT NOT NULL DEFAULT '',
    amount             DOUBLE PRECISION NOT NULL DEFAULT 0,
    final_amount       DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, id)
);

CREATE INDEX IF NOT EXISTS idx_sales_user_created
    ON sales (user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_sales_user_code
    ON sales (user_id, code);

CREATE TABLE IF NOT EXISTS user_filters (
    user_id    INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    payload    JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS temp_downloads (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER REFERENCES users(id) ON DELETE CASCADE,
    filename   TEXT NOT NULL,
    mime       TEXT NOT NULL,
    content    BYTEA NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_temp_downloads_expires
    ON temp_downloads (expires_at);

CREATE TABLE IF NOT EXISTS pending_registrations (
    email         TEXT PRIMARY KEY,
    name          TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    code_hash     TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    expires_at    DOUBLE PRECISION NOT NULL,
    sent_at       DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pending_logins (
    email      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash  TEXT NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 0,
    expires_at DOUBLE PRECISION NOT NULL,
    sent_at    DOUBLE PRECISION NOT NULL DEFAULT 0,
    next_url   TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS used_captchas (
    challenge  TEXT PRIMARY KEY,
    expires_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_used_captchas_expires
    ON used_captchas (expires_at);

CREATE TABLE IF NOT EXISTS rate_limits (
    bucket   TEXT PRIMARY KEY,
    hits     INTEGER NOT NULL DEFAULT 0,
    reset_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rate_limits_reset
    ON rate_limits (reset_at);

CREATE TABLE IF NOT EXISTS ai_conversations (
    id         TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title      TEXT NOT NULL DEFAULT '',
    messages   JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ai_conversations_user_updated
    ON ai_conversations (user_id, updated_at DESC);

ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE users ADD COLUMN IF NOT EXISTS is_blocked BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS admin_allowlist (
    email      TEXT PRIMARY KEY,
    added_by   TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO admin_allowlist (email, added_by)
VALUES ('contatolevipantaleao@gmail.com', 'system')
ON CONFLICT (email) DO NOTHING;

UPDATE users
SET is_admin = TRUE, is_blocked = FALSE
WHERE LOWER(email) = 'contatolevipantaleao@gmail.com'
  AND (is_admin IS DISTINCT FROM TRUE OR is_blocked IS DISTINCT FROM FALSE);

CREATE TABLE IF NOT EXISTS app_logs (
    id         BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    level      TEXT NOT NULL DEFAULT 'INFO',
    category   TEXT NOT NULL DEFAULT 'system',
    actor      TEXT NOT NULL DEFAULT '',
    message    TEXT NOT NULL DEFAULT '',
    meta       JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_app_logs_created
    ON app_logs (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_app_logs_level_cat
    ON app_logs (level, category, created_at DESC);

CREATE TABLE IF NOT EXISTS managed_api_keys (
    id             SERIAL PRIMARY KEY,
    provider       TEXT NOT NULL DEFAULT 'groq',
    label          TEXT NOT NULL DEFAULT '',
    api_key        TEXT NOT NULL,
    enabled        BOOLEAN NOT NULL DEFAULT TRUE,
    priority       INTEGER NOT NULL DEFAULT 100,
    last_status    TEXT NOT NULL DEFAULT '',
    last_error     TEXT NOT NULL DEFAULT '',
    last_tested_at TIMESTAMPTZ,
    added_by       TEXT NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (provider, api_key)
);

CREATE INDEX IF NOT EXISTS idx_managed_api_keys_provider
    ON managed_api_keys (provider, enabled, priority, id);

CREATE TABLE IF NOT EXISTS system_config (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
