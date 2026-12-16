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
"""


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
def get_user_by_email(email: str) -> dict | None:
    ensure_schema()
    norm = (email or "").strip().lower()
    if not norm:
        return None
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, email, name, password_hash, created_at FROM users WHERE email = %s",
                (norm,),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def get_user_by_id(user_id: int) -> dict | None:
    ensure_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, email, name, created_at FROM users WHERE id = %s",
                (int(user_id),),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def create_user(email: str, name: str, password_hash: str) -> dict:
    ensure_schema()
    norm = (email or "").strip().lower()
    clean_name = (name or "").strip()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (email, name, password_hash)
                VALUES (%s, %s, %s)
                RETURNING id, email, name, created_at
                """,
                (norm, clean_name, password_hash),
            )
            row = cur.fetchone()
        conn.commit()
        return dict(row)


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
