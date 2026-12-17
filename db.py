"""db.py — PostgreSQL persistence layer for SSM (Vercel / Cloud + optional local Postgres).

Reads connection string lazily from environment variables (supporting Neon,
Prisma Postgres, Supabase, and standard Postgres on Vercel):
  DATABASE_URL_POOLED -> DATABASE_URL -> POSTGRES_URL -> POSTGRES_URL_NON_POOLING

All queries are strictly scoped by `user_id` for multi-user isolation.
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
except Exception:  # pragma: no cover - allows offline runs without psycopg
    psycopg = None  # type: ignore
    dict_row = None  # type: ignore
    Jsonb = None  # type: ignore

_SCHEMA_INIT_LOCK = threading.Lock()
_SCHEMA_INITIALIZED = False

_FALLBACK_SCHEMA_SQL = """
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
CREATE INDEX IF NOT EXISTS idx_clients_user_created ON clients (user_id, created_at DESC);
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
CREATE INDEX IF NOT EXISTS idx_sales_user_created ON sales (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_sales_user_code ON sales (user_id, code);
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
CREATE INDEX IF NOT EXISTS idx_temp_downloads_expires ON temp_downloads (expires_at);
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
CREATE INDEX IF NOT EXISTS idx_used_captchas_expires ON used_captchas (expires_at);
CREATE TABLE IF NOT EXISTS rate_limits (
    bucket   TEXT PRIMARY KEY,
    hits     INTEGER NOT NULL DEFAULT 0,
    reset_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rate_limits_reset ON rate_limits (reset_at);
CREATE TABLE IF NOT EXISTS ai_conversations (
    id         TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title      TEXT NOT NULL DEFAULT '',
    messages   JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_ai_conversations_user_updated ON ai_conversations (user_id, updated_at DESC);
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
CREATE INDEX IF NOT EXISTS idx_app_logs_created ON app_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_app_logs_level_cat ON app_logs (level, category, created_at DESC);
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
CREATE INDEX IF NOT EXISTS idx_managed_api_keys_provider ON managed_api_keys (provider, enabled, priority, id);
CREATE TABLE IF NOT EXISTS system_config (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

ROOT_ADMIN_EMAIL = "contatolevipantaleao@gmail.com"
_LOG_WRITE_COUNTER = 0


def is_root_admin(email: str | None) -> bool:
    return (email or "").strip().lower() == ROOT_ADMIN_EMAIL


def get_database_url() -> str:
    for key in (
        "DATABASE_URL_POOLED",
        "DATABASE_URL",
        "POSTGRES_URL",
        "POSTGRES_URL_NON_POOLING",
    ):
        val = (os.environ.get(key) or "").strip()
        if val:
            if val.startswith("postgres://"):
                val = "postgresql://" + val[len("postgres://"):]
            return val
    return ""


def is_postgres_enabled() -> bool:
    return bool(get_database_url()) and psycopg is not None


def _load_schema_sql() -> str:
    p = Path(__file__).resolve().parent / "schema.sql"
    try:
        if p.exists():
            return p.read_text(encoding="utf-8")
    except Exception:
        pass
    return _FALLBACK_SCHEMA_SQL


@contextlib.contextmanager
def get_conn():
    if psycopg is None:
        raise RuntimeError("psycopg is not installed. Run: pip install psycopg[binary]")
    url = get_database_url()
    if not url:
        raise RuntimeError("DATABASE_URL is not configured.")

    try:
        from flask import g, has_request_context
    except Exception:
        has_request_context = None  # type: ignore
        g = None  # type: ignore

    if has_request_context is not None and has_request_context():
        conn = getattr(g, "_pg_conn", None)
        if conn is None or conn.closed:
            conn = psycopg.connect(url, row_factory=dict_row, connect_timeout=10)
            g._pg_conn = conn
        try:
            yield conn
        except Exception:
            with contextlib.suppress(Exception):
                if not conn.closed:
                    conn.rollback()
            raise
        return

    conn = psycopg.connect(url, row_factory=dict_row, connect_timeout=10)
    try:
        yield conn
    except Exception:
        with contextlib.suppress(Exception):
            if not conn.closed:
                conn.rollback()
        raise
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def close_request_conn(_exc=None) -> None:
    try:
        from flask import g, has_request_context
        if has_request_context():
            conn = getattr(g, "_pg_conn", None)
            if conn is not None:
                g._pg_conn = None
                with contextlib.suppress(Exception):
                    if not conn.closed:
                        conn.close()
    except Exception:
        pass


def ensure_schema() -> None:
    global _SCHEMA_INITIALIZED
    if _SCHEMA_INITIALIZED:
        return
    with _SCHEMA_INIT_LOCK:
        if _SCHEMA_INITIALIZED:
            return
        ddl = _load_schema_sql()
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(ddl)
            conn.commit()
        _SCHEMA_INITIALIZED = True


def _to_dt(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v
    if isinstance(v, str) and v.strip():
        try:
            return datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except Exception:
            pass
    return datetime.now(timezone.utc)


def _naive_local_dt(dt: Any) -> datetime:
    """Convert timezone-aware DB timestamps to naive datetime for compatibility
    with existing server.py date comparisons and formatting."""
    if isinstance(dt, datetime):
        if dt.tzinfo is not None:
            return dt.replace(tzinfo=None)
        return dt
    return _to_dt(dt).replace(tzinfo=None)


# --------------------------------------------------------------------------------------
# Users
# --------------------------------------------------------------------------------------
def _enrich_user_row(row: dict | None) -> dict | None:
    if not row:
        return None
    d = dict(row)
    em = str(d.get("email") or "").strip().lower()
    d["email"] = em
    d["is_root_admin"] = is_root_admin(em)
    d["is_admin"] = bool(d.get("is_admin") or d["is_root_admin"])
    d["is_blocked"] = False if d["is_root_admin"] else bool(d.get("is_blocked"))
    return d


def get_user_by_email(email: str) -> dict | None:
    ensure_schema()
    norm = (email or "").strip().lower()
    if not norm:
        return None
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.email, u.name, u.password_hash, u.created_at,
                       (u.is_admin OR a.email IS NOT NULL OR LOWER(u.email) = %s) AS is_admin,
                       u.is_blocked, u.last_seen_at
                FROM users u
                LEFT JOIN admin_allowlist a ON a.email = LOWER(u.email)
                WHERE LOWER(u.email) = %s
                """,
                (ROOT_ADMIN_EMAIL, norm),
            )
            row = cur.fetchone()
            return _enrich_user_row(row)


def get_user_by_id(user_id: int) -> dict | None:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.email, u.name, u.created_at,
                       (u.is_admin OR a.email IS NOT NULL OR LOWER(u.email) = %s) AS is_admin,
                       u.is_blocked, u.last_seen_at
                FROM users u
                LEFT JOIN admin_allowlist a ON a.email = LOWER(u.email)
                WHERE u.id = %s
                """,
                (ROOT_ADMIN_EMAIL, int(user_id)),
            )
            row = cur.fetchone()
            return _enrich_user_row(row)


def create_user(email: str, name: str, password_hash: str) -> dict:
    ensure_schema()
    norm = (email or "").strip().lower()
    clean_name = (name or "").strip()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM admin_allowlist WHERE email = %s", (norm,))
            grant_admin = is_root_admin(norm) or (cur.fetchone() is not None)
            cur.execute(
                """
                INSERT INTO users (email, name, password_hash, is_admin, is_blocked, last_seen_at)
                VALUES (%s, %s, %s, %s, FALSE, NOW())
                RETURNING id, email, name, created_at, is_admin, is_blocked, last_seen_at
                """,
                (norm, clean_name, password_hash, grant_admin),
            )
            row = cur.fetchone()
        conn.commit()
        return _enrich_user_row(row) or {}


def touch_user_last_seen(user_id: int) -> None:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET last_seen_at = NOW() WHERE id = %s",
                (int(user_id),),
            )
        conn.commit()


# --------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------
def load_settings(user_id: int, defaults: dict) -> dict:
    ensure_schema()
    out = dict(defaults)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT preferred_locale, theme_mode, setup_done, extra
                FROM user_settings WHERE user_id = %s
                """,
                (int(user_id),),
            )
            row = cur.fetchone()
    if row:
        extra = row.get("extra")
        if isinstance(extra, dict):
            out.update(extra)
        out["preferred_locale"] = row.get("preferred_locale") or defaults.get("preferred_locale", "auto")
        out["theme_mode"] = row.get("theme_mode") or defaults.get("theme_mode", "auto")
        out["setup_done"] = bool(row.get("setup_done"))
    return out


def save_settings(user_id: int, obj: dict) -> None:
    ensure_schema()
    d = dict(obj or {})
    pref = str(d.get("preferred_locale") or "auto")
    theme = str(d.get("theme_mode") or "auto")
    setup_done = bool(d.get("setup_done"))
    extra = {k: v for k, v in d.items() if k not in ("preferred_locale", "theme_mode", "setup_done")}
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_settings (user_id, preferred_locale, theme_mode, setup_done, extra, updated_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (user_id) DO UPDATE SET
                    preferred_locale = EXCLUDED.preferred_locale,
                    theme_mode = EXCLUDED.theme_mode,
                    setup_done = EXCLUDED.setup_done,
                    extra = EXCLUDED.extra,
                    updated_at = NOW()
                """,
                (int(user_id), pref, theme, setup_done, Jsonb(extra)),
            )
        conn.commit()


# --------------------------------------------------------------------------------------
# Business
# --------------------------------------------------------------------------------------
def load_business(user_id: int) -> dict:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT name, phone, addr1, tax_id, logo_dataurl, extra
                FROM businesses WHERE user_id = %s
                """,
                (int(user_id),),
            )
            row = cur.fetchone()
    if not row:
        return {}
    out: dict[str, Any] = {}
    if isinstance(row.get("extra"), dict):
        out.update(row["extra"])
    for k in ("name", "phone", "addr1", "tax_id", "logo_dataurl"):
        val = row.get(k) or ""
        if val or k in out:
            out[k] = val
    return out


def save_business(user_id: int, data: dict) -> None:
    ensure_schema()
    d = dict(data or {})
    known = ("name", "phone", "addr1", "tax_id", "logo_dataurl")
    extra = {k: v for k, v in d.items() if k not in known}
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO businesses (user_id, name, phone, addr1, tax_id, logo_dataurl, extra, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (user_id) DO UPDATE SET
                    name = EXCLUDED.name,
                    phone = EXCLUDED.phone,
                    addr1 = EXCLUDED.addr1,
                    tax_id = EXCLUDED.tax_id,
                    logo_dataurl = EXCLUDED.logo_dataurl,
                    extra = EXCLUDED.extra,
                    updated_at = NOW()
                """,
                (
                    int(user_id),
                    str(d.get("name") or ""),
                    str(d.get("phone") or ""),
                    str(d.get("addr1") or ""),
                    str(d.get("tax_id") or ""),
                    str(d.get("logo_dataurl") or ""),
                    Jsonb(extra),
                ),
            )
        conn.commit()


# --------------------------------------------------------------------------------------
# Clients
# --------------------------------------------------------------------------------------
def load_clients(user_id: int) -> list[dict]:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT code, name, address, contact, client_description, sales_count, created_at
                FROM clients
                WHERE user_id = %s
                ORDER BY created_at DESC
                """,
                (int(user_id),),
            )
            rows = cur.fetchall()
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        ca = d.get("created_at")
        if isinstance(ca, datetime):
            d["created_at"] = _naive_local_dt(ca).isoformat()
        elif not isinstance(ca, str):
            d["created_at"] = datetime.now().isoformat()
        d["sales_count"] = int(d.get("sales_count") or 0)
        out.append(d)
    return out


def save_clients(user_id: int, items: list[dict]) -> bool:
    ensure_schema()
    uid = int(user_id)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM clients WHERE user_id = %s", (uid,))
            if items:
                rows = []
                seen_codes: set[str] = set()
                for c in items:
                    code = str((c or {}).get("code") or "").strip()
                    if not code or code in seen_codes:
                        continue
                    seen_codes.add(code)
                    rows.append((
                        uid,
                        code,
                        str(c.get("name") or ""),
                        str(c.get("address") or ""),
                        str(c.get("contact") or ""),
                        str(c.get("client_description") or c.get("description") or ""),
                        int(c.get("sales_count") or 0),
                        _to_dt(c.get("created_at")),
                    ))
                if rows:
                    cur.executemany(
                        """
                        INSERT INTO clients
                            (user_id, code, name, address, contact, client_description, sales_count, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        rows,
                    )
        conn.commit()
    return True


# --------------------------------------------------------------------------------------
# Sales
# --------------------------------------------------------------------------------------
def load_sales_raw(user_id: int) -> list[dict]:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, code, name, address, contact, client_description,
                       product, sale_description, amount, final_amount, created_at
                FROM sales
                WHERE user_id = %s
                ORDER BY created_at DESC
                """,
                (int(user_id),),
            )
            rows = cur.fetchall()
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        d["created_at"] = _naive_local_dt(d.get("created_at"))
        out.append(d)
    return out


def save_sales_raw(user_id: int, items: list[dict]) -> bool:
    ensure_schema()
    uid = int(user_id)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM sales WHERE user_id = %s", (uid,))
            if items:
                rows = []
                seen_ids: set[int] = set()
                next_id = 1
                for s in items:
                    sid = int((s or {}).get("id") or 0)
                    if sid <= 0 or sid in seen_ids:
                        while next_id in seen_ids:
                            next_id += 1
                        sid = next_id
                    seen_ids.add(sid)
                    next_id = max(next_id, sid + 1)
                    rows.append((
                        uid,
                        sid,
                        str(s.get("code") or ""),
                        str(s.get("name") or ""),
                        str(s.get("address") or ""),
                        str(s.get("contact") or ""),
                        str(s.get("client_description") or ""),
                        str(s.get("product") or ""),
                        str(s.get("sale_description") or ""),
                        float(s.get("amount") or 0.0),
                        float(s.get("final_amount") or 0.0),
                        _to_dt(s.get("created_at")),
                    ))
                if rows:
                    cur.executemany(
                        """
                        INSERT INTO sales
                            (user_id, id, code, name, address, contact, client_description,
                             product, sale_description, amount, final_amount, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        rows,
                    )
        conn.commit()
    return True


# --------------------------------------------------------------------------------------
# Filters
# --------------------------------------------------------------------------------------
def load_filters(user_id: int) -> dict:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT payload FROM user_filters WHERE user_id = %s", (int(user_id),))
            row = cur.fetchone()
    if row and isinstance(row.get("payload"), dict):
        return dict(row["payload"])
    return {}


def save_filters(user_id: int, payload: dict) -> None:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_filters (user_id, payload, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (user_id) DO UPDATE SET
                    payload = EXCLUDED.payload,
                    updated_at = NOW()
                """,
                (int(user_id), Jsonb(payload or {})),
            )
        conn.commit()


# --------------------------------------------------------------------------------------
# Temporary downloads (serverless-safe PDF / CSV / data.json exports)
# --------------------------------------------------------------------------------------
def put_temp_download(token: str, user_id: int | None, filename: str, mime: str, content: bytes, expires_at: float) -> None:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO temp_downloads (token, user_id, filename, mime, content, expires_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (token) DO UPDATE SET
                    user_id = EXCLUDED.user_id,
                    filename = EXCLUDED.filename,
                    mime = EXCLUDED.mime,
                    content = EXCLUDED.content,
                    expires_at = EXCLUDED.expires_at
                """,
                (token, int(user_id) if user_id is not None else None, filename, mime, content, float(expires_at)),
            )
        conn.commit()


def peek_temp_download(token: str, user_id: int | None = None):
    ensure_schema()
    now = time.time()
    with get_conn() as conn:
        with conn.cursor() as cur:
            if user_id is not None:
                cur.execute(
                    """
                    SELECT content, filename, mime, expires_at
                    FROM temp_downloads
                    WHERE token = %s AND (user_id = %s OR user_id IS NULL)
                    """,
                    (token, int(user_id)),
                )
            else:
                cur.execute(
                    "SELECT content, filename, mime, expires_at FROM temp_downloads WHERE token = %s",
                    (token,),
                )
            row = cur.fetchone()
    if not row:
        return None
    if float(row["expires_at"]) < now:
        with contextlib.suppress(Exception):
            gc_temp_downloads()
        return None
    return (bytes(row["content"]), str(row["filename"]), str(row["mime"]), float(row["expires_at"]))


def gc_temp_downloads() -> None:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM temp_downloads WHERE expires_at < %s", (time.time(),))
        conn.commit()


# --------------------------------------------------------------------------------------
# Pending email-verified registrations
# --------------------------------------------------------------------------------------
def upsert_pending_registration(
    email: str,
    name: str,
    password_hash: str,
    code_hash: str,
    expires_at: float,
    sent_at: float,
) -> None:
    ensure_schema()
    norm = (email or "").strip().lower()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pending_registrations
                    (email, name, password_hash, code_hash, attempts, expires_at, sent_at, created_at)
                VALUES (%s, %s, %s, %s, 0, %s, %s, NOW())
                ON CONFLICT (email) DO UPDATE SET
                    name = EXCLUDED.name,
                    password_hash = EXCLUDED.password_hash,
                    code_hash = EXCLUDED.code_hash,
                    attempts = 0,
                    expires_at = EXCLUDED.expires_at,
                    sent_at = EXCLUDED.sent_at
                """,
                (norm, (name or "").strip(), password_hash, code_hash, float(expires_at), float(sent_at)),
            )
        conn.commit()


def get_pending_registration(email: str) -> dict | None:
    ensure_schema()
    norm = (email or "").strip().lower()
    if not norm:
        return None
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT email, name, password_hash, code_hash, attempts, expires_at, sent_at
                FROM pending_registrations
                WHERE email = %s
                """,
                (norm,),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def increment_pending_attempts(email: str) -> int:
    ensure_schema()
    norm = (email or "").strip().lower()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE pending_registrations
                SET attempts = attempts + 1
                WHERE email = %s
                RETURNING attempts
                """,
                (norm,),
            )
            row = cur.fetchone()
        conn.commit()
        return int(row["attempts"]) if row else 0


def delete_pending_registration(email: str) -> None:
    ensure_schema()
    norm = (email or "").strip().lower()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM pending_registrations WHERE email = %s", (norm,))
        conn.commit()


# --------------------------------------------------------------------------------------
# Pending email-verified logins (login OTP)
# --------------------------------------------------------------------------------------
def upsert_pending_login(
    email: str,
    user_id: int,
    code_hash: str,
    expires_at: float,
    sent_at: float,
    next_url: str = "",
) -> None:
    ensure_schema()
    norm = (email or "").strip().lower()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pending_logins
                    (email, user_id, code_hash, attempts, expires_at, sent_at, next_url, created_at)
                VALUES (%s, %s, %s, 0, %s, %s, %s, NOW())
                ON CONFLICT (email) DO UPDATE SET
                    user_id = EXCLUDED.user_id,
                    code_hash = EXCLUDED.code_hash,
                    attempts = 0,
                    expires_at = EXCLUDED.expires_at,
                    sent_at = EXCLUDED.sent_at,
                    next_url = EXCLUDED.next_url
                """,
                (norm, int(user_id), code_hash, float(expires_at), float(sent_at), (next_url or "").strip()),
            )
        conn.commit()


def get_pending_login(email: str) -> dict | None:
    ensure_schema()
    norm = (email or "").strip().lower()
    if not norm:
        return None
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT email, user_id, code_hash, attempts, expires_at, sent_at, next_url
                FROM pending_logins
                WHERE email = %s
                """,
                (norm,),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def increment_pending_login_attempts(email: str) -> int:
    ensure_schema()
    norm = (email or "").strip().lower()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE pending_logins
                SET attempts = attempts + 1
                WHERE email = %s
                RETURNING attempts
                """,
                (norm,),
            )
            row = cur.fetchone()
        conn.commit()
        return int(row["attempts"]) if row else 0


def delete_pending_login(email: str) -> None:
    ensure_schema()
    norm = (email or "").strip().lower()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM pending_logins WHERE email = %s", (norm,))
        conn.commit()


# --------------------------------------------------------------------------------------
# Single-use CAPTCHA replay protection
# --------------------------------------------------------------------------------------
def consume_captcha_challenge(challenge: str, expires_at: float) -> bool:
    """Record a solved CAPTCHA challenge atomically. Returns True if unused,
    False if already consumed (replay attempt)."""
    ensure_schema()
    now = time.time()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM used_captchas WHERE expires_at < %s", (now,))
            cur.execute(
                """
                INSERT INTO used_captchas (challenge, expires_at)
                VALUES (%s, %s)
                ON CONFLICT (challenge) DO NOTHING
                RETURNING challenge
                """,
                (challenge, float(expires_at)),
            )
            row = cur.fetchone()
        conn.commit()
        return row is not None


# --------------------------------------------------------------------------------------
# Persistent Rate Limiting (shared across Vercel Serverless instances)
# --------------------------------------------------------------------------------------
def check_rate_limit(bucket: str, limit: int, window_sec: float) -> tuple[bool, int]:
    """Atomically increment a fixed-window rate limit counter in PostgreSQL.
    Returns (allowed, retry_after_seconds)."""
    ensure_schema()
    now = time.time()
    next_reset = now + float(window_sec)
    key = (bucket or "").strip()[:200]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM rate_limits WHERE reset_at < %s", (now - 60.0,))
            cur.execute(
                """
                INSERT INTO rate_limits (bucket, hits, reset_at)
                VALUES (%s, 1, %s)
                ON CONFLICT (bucket) DO UPDATE SET
                    hits = CASE
                        WHEN rate_limits.reset_at <= %s THEN 1
                        ELSE rate_limits.hits + 1
                    END,
                    reset_at = CASE
                        WHEN rate_limits.reset_at <= %s THEN %s
                        ELSE rate_limits.reset_at
                    END
                RETURNING hits, reset_at
                """,
                (key, next_reset, now, now, next_reset),
            )
            row = cur.fetchone()
        conn.commit()
        if not row:
            return True, 0
        hits = int(row["hits"])
        reset_at = float(row["reset_at"])
        if hits > int(limit):
            retry_after = max(1, int(reset_at - now + 0.99))
            return False, retry_after
        return True, 0


# --------------------------------------------------------------------------------------
# AI Assistant Conversations (per-user persistent history)
# --------------------------------------------------------------------------------------
def list_ai_conversations(user_id: int, limit: int = 40) -> list[dict]:
    ensure_schema()
    uid = int(user_id)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, title, updated_at
                FROM ai_conversations
                WHERE user_id = %s
                ORDER BY updated_at DESC
                LIMIT %s
                """,
                (uid, max(1, min(int(limit), 100))),
            )
            rows = cur.fetchall() or []
            out = []
            for r in rows:
                dt = r.get("updated_at")
                out.append({
                    "id": str(r.get("id") or ""),
                    "title": str(r.get("title") or ""),
                    "updated_at": dt.isoformat() if isinstance(dt, datetime) else str(dt or ""),
                })
            return out


def get_ai_conversation(user_id: int, conv_id: str) -> dict | None:
    ensure_schema()
    uid = int(user_id)
    cid = str(conv_id or "").strip()
    if not cid:
        return None
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, title, messages, updated_at
                FROM ai_conversations
                WHERE user_id = %s AND id = %s
                """,
                (uid, cid),
            )
            r = cur.fetchone()
            if not r:
                return None
            msgs = r.get("messages")
            if isinstance(msgs, str):
                try:
                    msgs = json.loads(msgs)
                except Exception:
                    msgs = []
            dt = r.get("updated_at")
            return {
                "id": str(r.get("id") or ""),
                "title": str(r.get("title") or ""),
                "messages": msgs if isinstance(msgs, list) else [],
                "updated_at": dt.isoformat() if isinstance(dt, datetime) else str(dt or ""),
            }


def upsert_ai_conversation(user_id: int, conv_id: str, title: str, messages: list[dict]) -> dict:
    ensure_schema()
    uid = int(user_id)
    cid = str(conv_id or "").strip()[:64]
    clean_title = str(title or "").strip()[:120]
    clean_msgs = []
    for m in (messages or [])[-80:]:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").strip().lower()
        content = str(m.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            clean_msgs.append({"role": role, "content": content[:8000]})
    now_dt = datetime.now(timezone.utc)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ai_conversations (id, user_id, title, messages, updated_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                    title = CASE WHEN EXCLUDED.title <> '' THEN EXCLUDED.title ELSE ai_conversations.title END,
                    messages = EXCLUDED.messages,
                    updated_at = EXCLUDED.updated_at
                WHERE ai_conversations.user_id = %s
                """,
                (cid, uid, clean_title, Jsonb(clean_msgs), now_dt, uid),
            )
        conn.commit()
    return {
        "id": cid,
        "title": clean_title,
        "messages": clean_msgs,
        "updated_at": now_dt.isoformat(),
    }


def delete_ai_conversation(user_id: int, conv_id: str) -> bool:
    ensure_schema()
    uid = int(user_id)
    cid = str(conv_id or "").strip()
    if not cid:
        return False
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM ai_conversations WHERE user_id = %s AND id = %s",
                (uid, cid),
            )
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted


# --------------------------------------------------------------------------------------
# Admin Management & Persistent App Logs
# --------------------------------------------------------------------------------------
def _iso(dt: Any) -> str:
    if isinstance(dt, datetime):
        return dt.isoformat()
    return str(dt or "")


def admin_get_overview() -> dict:
    ensure_schema()
    now_ts = time.time()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM users) AS total_users,
                    (SELECT COUNT(*) FROM users u
                        LEFT JOIN admin_allowlist a ON a.email = LOWER(u.email)
                        WHERE u.is_admin OR a.email IS NOT NULL OR LOWER(u.email) = %s) AS total_admins,
                    (SELECT COUNT(*) FROM users WHERE is_blocked AND LOWER(email) <> %s) AS blocked_users,
                    (SELECT COUNT(*) FROM users WHERE last_seen_at >= NOW() - INTERVAL '24 hours') AS active_24h,
                    (SELECT COUNT(*) FROM pending_registrations WHERE expires_at >= %s) AS pending_registrations,
                    (SELECT COUNT(*) FROM pending_logins WHERE expires_at >= %s) AS pending_logins,
                    (SELECT COUNT(*) FROM sales) AS total_sales,
                    (SELECT COUNT(*) FROM clients) AS total_clients,
                    (SELECT COUNT(*) FROM ai_conversations) AS total_ai_chats,
                    (SELECT COUNT(*) FROM app_logs WHERE created_at >= NOW() - INTERVAL '24 hours') AS logs_24h,
                    (SELECT COUNT(*) FROM app_logs WHERE level = 'ERROR' AND created_at >= NOW() - INTERVAL '24 hours') AS errors_24h,
                    (SELECT COUNT(*) FROM admin_allowlist) AS allowlist_count
                """,
                (ROOT_ADMIN_EMAIL, ROOT_ADMIN_EMAIL, now_ts, now_ts),
            )
            row = cur.fetchone() or {}
            return {k: int(v or 0) for k, v in dict(row).items()}


def admin_list_users(search: str = "", filt: str = "all", limit: int = 200) -> list[dict]:
    ensure_schema()
    q = (search or "").strip().lower()
    f = (filt or "all").strip().lower()
    lim = max(1, min(int(limit or 200), 500))
    where_parts = ["1=1"]
    params: list[Any] = [ROOT_ADMIN_EMAIL]
    if q:
        like = f"%{q}%"
        where_parts.append(
            "(LOWER(u.email) LIKE %s OR LOWER(u.name) LIKE %s OR LOWER(COALESCE(b.name, '')) LIKE %s OR CAST(u.id AS TEXT) = %s)"
        )
        params.extend([like, like, like, q])
    if f == "admins":
        where_parts.append("(u.is_admin OR a.email IS NOT NULL OR LOWER(u.email) = %s)")
        params.append(ROOT_ADMIN_EMAIL)
    elif f == "blocked":
        where_parts.append("(u.is_blocked AND LOWER(u.email) <> %s)")
        params.append(ROOT_ADMIN_EMAIL)
    params.append(lim)
    sql = f"""
        SELECT
            u.id,
            u.email,
            u.name,
            u.created_at,
            u.last_seen_at,
            (u.is_admin OR a.email IS NOT NULL OR LOWER(u.email) = %s) AS is_admin,
            u.is_blocked,
            COALESCE(b.name, '') AS business_name,
            COALESCE(s.cnt, 0) AS sales_count,
            COALESCE(s.total_final, 0) AS sales_total,
            COALESCE(c.cnt, 0) AS clients_count,
            COALESCE(ai.cnt, 0) AS ai_chats_count
        FROM users u
        LEFT JOIN admin_allowlist a ON a.email = LOWER(u.email)
        LEFT JOIN businesses b ON b.user_id = u.id
        LEFT JOIN (
            SELECT user_id, COUNT(*) AS cnt, COALESCE(SUM(final_amount), 0) AS total_final
            FROM sales GROUP BY user_id
        ) s ON s.user_id = u.id
        LEFT JOIN (
            SELECT user_id, COUNT(*) AS cnt
            FROM clients GROUP BY user_id
        ) c ON c.user_id = u.id
        LEFT JOIN (
            SELECT user_id, COUNT(*) AS cnt
            FROM ai_conversations GROUP BY user_id
        ) ai ON ai.user_id = u.id
        WHERE {' AND '.join(where_parts)}
        ORDER BY u.created_at DESC, u.id DESC
        LIMIT %s
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall() or []
            out = []
            for r in rows:
                em = str(r.get("email") or "").strip().lower()
                root = is_root_admin(em)
                out.append({
                    "id": int(r["id"]),
                    "email": em,
                    "name": str(r.get("name") or ""),
                    "business_name": str(r.get("business_name") or ""),
                    "is_admin": bool(r.get("is_admin") or root),
                    "is_root_admin": root,
                    "is_blocked": False if root else bool(r.get("is_blocked")),
                    "sales_count": int(r.get("sales_count") or 0),
                    "sales_total": round(float(r.get("sales_total") or 0.0), 2),
                    "clients_count": int(r.get("clients_count") or 0),
                    "ai_chats_count": int(r.get("ai_chats_count") or 0),
                    "created_at": _iso(r.get("created_at")),
                    "last_seen_at": _iso(r.get("last_seen_at")),
                })
            return out


def admin_get_user_detail(identifier: str) -> dict | None:
    ident = str(identifier or "").strip().lower()
    if not ident:
        return None
    users = admin_list_users(search=ident, limit=50)
    for u in users:
        if u["email"] == ident or str(u["id"]) == ident:
            return u
    return None


def admin_list_admins() -> list[dict]:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    LOWER(a.email) AS email,
                    a.added_by,
                    a.created_at,
                    u.id AS user_id,
                    COALESCE(u.name, '') AS name
                FROM admin_allowlist a
                LEFT JOIN users u ON LOWER(u.email) = LOWER(a.email)
                ORDER BY (LOWER(a.email) = %s) DESC, a.created_at ASC
                """,
                (ROOT_ADMIN_EMAIL,),
            )
            rows = cur.fetchall() or []
            seen = set()
            out = []
            for r in rows:
                em = str(r.get("email") or "").strip().lower()
                if not em or em in seen:
                    continue
                seen.add(em)
                out.append({
                    "email": em,
                    "is_root": is_root_admin(em),
                    "added_by": str(r.get("added_by") or ""),
                    "created_at": _iso(r.get("created_at")),
                    "registered": r.get("user_id") is not None,
                    "user_id": int(r["user_id"]) if r.get("user_id") is not None else None,
                    "name": str(r.get("name") or ""),
                })
            # Also include any user with is_admin=TRUE not yet in allowlist
            cur.execute(
                "SELECT id, LOWER(email) AS email, name, created_at FROM users WHERE is_admin = TRUE"
            )
            for r in (cur.fetchall() or []):
                em = str(r.get("email") or "").strip().lower()
                if em and em not in seen:
                    seen.add(em)
                    out.append({
                        "email": em,
                        "is_root": is_root_admin(em),
                        "added_by": "system",
                        "created_at": _iso(r.get("created_at")),
                        "registered": True,
                        "user_id": int(r["id"]),
                        "name": str(r.get("name") or ""),
                    })
            return out


def admin_add_admin(email: str, added_by: str) -> dict:
    ensure_schema()
    norm = (email or "").strip().lower()
    by = (added_by or "").strip().lower()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO admin_allowlist (email, added_by)
                VALUES (%s, %s)
                ON CONFLICT (email) DO NOTHING
                """,
                (norm, by),
            )
            cur.execute(
                "UPDATE users SET is_admin = TRUE, is_blocked = FALSE WHERE LOWER(email) = %s RETURNING id, name",
                (norm,),
            )
            u = cur.fetchone()
        conn.commit()
    return {
        "email": norm,
        "is_root": is_root_admin(norm),
        "registered": u is not None,
        "user_id": int(u["id"]) if u else None,
        "name": str(u.get("name") or "") if u else "",
    }


def admin_remove_admin(email: str) -> bool:
    ensure_schema()
    norm = (email or "").strip().lower()
    if not norm or is_root_admin(norm):
        return False
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM admin_allowlist WHERE LOWER(email) = %s", (norm,))
            c1 = cur.rowcount
            cur.execute("UPDATE users SET is_admin = FALSE WHERE LOWER(email) = %s", (norm,))
            c2 = cur.rowcount
        conn.commit()
    return (c1 + c2) > 0


def admin_set_blocked(user_id: int, blocked: bool) -> dict | None:
    ensure_schema()
    u = get_user_by_id(user_id)
    if not u:
        return None
    if u.get("is_root_admin"):
        raise ValueError("Cannot block the root admin account.")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET is_blocked = %s WHERE id = %s",
                (bool(blocked), int(user_id)),
            )
            if blocked:
                cur.execute("DELETE FROM pending_logins WHERE user_id = %s", (int(user_id),))
        conn.commit()
    return get_user_by_id(user_id)


def admin_update_user(user_id: int, *, name: str | None = None, password_hash: str | None = None) -> dict | None:
    ensure_schema()
    u = get_user_by_id(user_id)
    if not u:
        return None
    sets = []
    params: list[Any] = []
    if name is not None:
        sets.append("name = %s")
        params.append(str(name).strip()[:120])
    if password_hash is not None:
        sets.append("password_hash = %s")
        params.append(str(password_hash))
    if not sets:
        return u
    params.append(int(user_id))
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = %s", params)
        conn.commit()
    return get_user_by_id(user_id)


def admin_delete_user(user_id: int) -> dict | None:
    ensure_schema()
    u = get_user_by_id(user_id)
    if not u:
        return None
    if u.get("is_root_admin"):
        raise ValueError("Cannot delete the root admin account.")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM admin_allowlist WHERE LOWER(email) = %s", (u["email"],))
            cur.execute("DELETE FROM pending_registrations WHERE LOWER(email) = %s", (u["email"],))
            cur.execute("DELETE FROM users WHERE id = %s", (int(user_id),))
        conn.commit()
    return u


def admin_list_pending() -> dict:
    ensure_schema()
    now_ts = time.time()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT email, name, attempts, expires_at, created_at
                FROM pending_registrations
                ORDER BY created_at DESC
                LIMIT 50
                """
            )
            regs = []
            for r in (cur.fetchall() or []):
                regs.append({
                    "email": str(r.get("email") or ""),
                    "name": str(r.get("name") or ""),
                    "attempts": int(r.get("attempts") or 0),
                    "expired": float(r.get("expires_at") or 0) < now_ts,
                    "created_at": _iso(r.get("created_at")),
                })
            cur.execute(
                """
                SELECT email, user_id, attempts, expires_at, created_at
                FROM pending_logins
                ORDER BY created_at DESC
                LIMIT 50
                """
            )
            logins = []
            for r in (cur.fetchall() or []):
                logins.append({
                    "email": str(r.get("email") or ""),
                    "user_id": int(r.get("user_id") or 0),
                    "attempts": int(r.get("attempts") or 0),
                    "expired": float(r.get("expires_at") or 0) < now_ts,
                    "created_at": _iso(r.get("created_at")),
                })
            return {"registrations": regs, "logins": logins}


def admin_delete_pending_registration(email: str) -> bool:
    ensure_schema()
    norm = (email or "").strip().lower()
    if not norm:
        return False
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM pending_registrations WHERE LOWER(email) = %s", (norm,))
            deleted = cur.rowcount > 0
        conn.commit()
    return deleted


def admin_clear_rate_limits() -> int:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM rate_limits")
            n = cur.rowcount
        conn.commit()
    return int(n or 0)


def append_app_log(
    level: str,
    category: str,
    message: str,
    actor: str = "",
    meta: dict | None = None,
) -> int | None:
    global _LOG_WRITE_COUNTER
    ensure_schema()
    lvl = str(level or "INFO").strip().upper()[:12]
    cat = str(category or "system").strip().lower()[:24]
    msg = str(message or "").strip()[:1000]
    act = str(actor or "").strip()[:160]
    m = meta if isinstance(meta, dict) else {}
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO app_logs (level, category, actor, message, meta)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id
                """,
                (lvl, cat, act, msg, Jsonb(m)),
            )
            row = cur.fetchone()
            _LOG_WRITE_COUNTER += 1
            if _LOG_WRITE_COUNTER % 50 == 0:
                cur.execute(
                    """
                    DELETE FROM app_logs
                    WHERE id NOT IN (
                        SELECT id FROM app_logs ORDER BY id DESC LIMIT 2500
                    )
                    """
                )
        conn.commit()
        return int(row["id"]) if row else None


def list_app_logs(
    limit: int = 100,
    after_id: int | None = None,
    level: str = "",
    category: str = "",
    search: str = "",
) -> list[dict]:
    ensure_schema()
    lim = max(1, min(int(limit or 100), 300))
    where_parts = ["1=1"]
    params: list[Any] = []
    if after_id is not None and int(after_id) > 0:
        where_parts.append("id > %s")
        params.append(int(after_id))
    lvl = (level or "").strip().upper()
    if lvl and lvl != "ALL":
        where_parts.append("level = %s")
        params.append(lvl)
    cat = (category or "").strip().lower()
    if cat and cat != "all":
        where_parts.append("category = %s")
        params.append(cat)
    q = (search or "").strip().lower()
    if q:
        like = f"%{q}%"
        where_parts.append("(LOWER(message) LIKE %s OR LOWER(actor) LIKE %s OR LOWER(category) LIKE %s)")
        params.extend([like, like, like])
    params.append(lim)
    order_dir = "ASC" if (after_id is not None and int(after_id) > 0) else "DESC"
    sql = f"""
        SELECT id, created_at, level, category, actor, message, meta
        FROM app_logs
        WHERE {' AND '.join(where_parts)}
        ORDER BY id {order_dir}
        LIMIT %s
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall() or []
    out = []
    for r in rows:
        out.append({
            "id": int(r["id"]),
            "created_at": _iso(r.get("created_at")),
            "level": str(r.get("level") or "INFO"),
            "category": str(r.get("category") or "system"),
            "actor": str(r.get("actor") or ""),
            "message": str(r.get("message") or ""),
            "meta": r.get("meta") if isinstance(r.get("meta"), dict) else {},
        })
    if order_dir == "DESC":
        out.reverse()
    return out


def clear_app_logs() -> int:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM app_logs")
            n = cur.rowcount
        conn.commit()
    return int(n or 0)


# --------------------------------------------------------------------------------------
# Managed External API Keys & System Config
# --------------------------------------------------------------------------------------
def list_managed_api_keys(provider: str = "") -> list[dict]:
    ensure_schema()
    prov = (provider or "").strip().lower()
    with get_conn() as conn:
        with conn.cursor() as cur:
            if prov:
                cur.execute(
                    """
                    SELECT id, provider, label, api_key, enabled, priority,
                           last_status, last_error, last_tested_at, added_by, created_at
                    FROM managed_api_keys
                    WHERE provider = %s
                    ORDER BY priority ASC, id ASC
                    """,
                    (prov,),
                )
            else:
                cur.execute(
                    """
                    SELECT id, provider, label, api_key, enabled, priority,
                           last_status, last_error, last_tested_at, added_by, created_at
                    FROM managed_api_keys
                    ORDER BY provider ASC, priority ASC, id ASC
                    """
                )
            rows = cur.fetchall() or []
    out = []
    for r in rows:
        out.append({
            "id": int(r["id"]),
            "provider": str(r.get("provider") or "groq").strip().lower(),
            "label": str(r.get("label") or ""),
            "api_key": str(r.get("api_key") or ""),
            "enabled": bool(r.get("enabled")),
            "priority": int(r.get("priority") or 100),
            "last_status": str(r.get("last_status") or ""),
            "last_error": str(r.get("last_error") or ""),
            "last_tested_at": _iso(r.get("last_tested_at")),
            "added_by": str(r.get("added_by") or ""),
            "created_at": _iso(r.get("created_at")),
        })
    return out


def get_managed_api_key(key_id: int) -> dict | None:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, provider, label, api_key, enabled, priority,
                       last_status, last_error, last_tested_at, added_by, created_at
                FROM managed_api_keys
                WHERE id = %s
                """,
                (int(key_id),),
            )
            r = cur.fetchone()
    if not r:
        return None
    return {
        "id": int(r["id"]),
        "provider": str(r.get("provider") or "groq").strip().lower(),
        "label": str(r.get("label") or ""),
        "api_key": str(r.get("api_key") or ""),
        "enabled": bool(r.get("enabled")),
        "priority": int(r.get("priority") or 100),
        "last_status": str(r.get("last_status") or ""),
        "last_error": str(r.get("last_error") or ""),
        "last_tested_at": _iso(r.get("last_tested_at")),
        "added_by": str(r.get("added_by") or ""),
        "created_at": _iso(r.get("created_at")),
    }


def add_managed_api_key(
    provider: str,
    api_key: str,
    label: str = "",
    added_by: str = "",
    priority: int = 100,
) -> tuple[dict | None, bool]:
    ensure_schema()
    prov = (provider or "groq").strip().lower()
    raw = (api_key or "").strip()
    lbl = (label or "").strip()[:80]
    by = (added_by or "").strip().lower()[:160]
    if not raw:
        return None, False
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO managed_api_keys (provider, label, api_key, enabled, priority, added_by)
                VALUES (%s, %s, %s, TRUE, %s, %s)
                ON CONFLICT (provider, api_key) DO NOTHING
                RETURNING id
                """,
                (prov, lbl, raw, int(priority), by),
            )
            row = cur.fetchone()
        conn.commit()
    if not row:
        return None, False
    return get_managed_api_key(int(row["id"])), True


def update_managed_api_key(
    key_id: int,
    *,
    enabled: bool | None = None,
    label: str | None = None,
    priority: int | None = None,
    last_status: str | None = None,
    last_error: str | None = None,
    tested: bool = False,
) -> dict | None:
    ensure_schema()
    sets = []
    params: list[Any] = []
    if enabled is not None:
        sets.append("enabled = %s")
        params.append(bool(enabled))
    if label is not None:
        sets.append("label = %s")
        params.append(str(label).strip()[:80])
    if priority is not None:
        sets.append("priority = %s")
        params.append(int(priority))
    if last_status is not None:
        sets.append("last_status = %s")
        params.append(str(last_status).strip()[:32])
    if last_error is not None:
        sets.append("last_error = %s")
        params.append(str(last_error).strip()[:240])
    if tested:
        sets.append("last_tested_at = NOW()")
    if not sets:
        return get_managed_api_key(key_id)
    params.append(int(key_id))
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"UPDATE managed_api_keys SET {', '.join(sets)} WHERE id = %s", params)
        conn.commit()
    return get_managed_api_key(key_id)


def delete_managed_api_key(key_id: int) -> dict | None:
    ensure_schema()
    row = get_managed_api_key(key_id)
    if not row:
        return None
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM managed_api_keys WHERE id = %s", (int(key_id),))
        conn.commit()
    return row


def get_system_config(key: str, default: Any = None) -> Any:
    ensure_schema()
    k = str(key or "").strip()
    if not k:
        return default
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM system_config WHERE key = %s", (k,))
            row = cur.fetchone()
    if not row:
        return default
    return row.get("value")


def set_system_config(key: str, value: Any) -> None:
    ensure_schema()
    k = str(key or "").strip()[:80]
    if not k:
        return
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO system_config (key, value, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (key) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_at = NOW()
                """,
                (k, Jsonb(value)),
            )
        conn.commit()
