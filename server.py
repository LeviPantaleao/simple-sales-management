# server.py â€” completo â€” adaptado para o sales.html atual (r.amount / r.final_amount / r.sale_description)
from __future__ import annotations

import sys
import os
import re
import unicodedata
import json
import csv
import base64
import mimetypes
import random
import shutil
import contextlib
import time as _time
import hmac
import hashlib
import secrets
import logging
import shlex
from uuid import uuid4
from pathlib import Path
from datetime import datetime, date, timedelta, timezone
from collections import defaultdict, deque

from flask import (
    Flask, Response, abort, flash, jsonify, make_response, redirect,
    render_template, request, url_for, g, send_from_directory,
    session, has_request_context, stream_with_context,
)
from flask_babel import Babel, get_locale
from flask_wtf.csrf import CSRFProtect, CSRFError
from flask_limiter import Limiter
from babel.dates import get_month_names, format_datetime
from babel.numbers import format_decimal
from babel.core import Locale
from werkzeug.security import generate_password_hash, check_password_hash

# Carrega .env.local / .env em desenvolvimento local (ignorado se nao instalado)
try:
    from dotenv import load_dotenv as _load_dotenv
    _env_root = Path(__file__).resolve().parent
    for _env_name in (".env.local", ".env"):
        _env_path = _env_root / _env_name
        if _env_path.exists():
            _load_dotenv(_env_path, override=False)
except Exception:
    pass

import db as _pg
import captcha as _captcha
import mailer as _mailer
import ai_assistant as _ai

IS_VERCEL = bool(os.environ.get("VERCEL"))


def _use_postgres() -> bool:
    return _pg.is_postgres_enabled()


def _is_cloud_mode() -> bool:
    return IS_VERCEL or _use_postgres()

# === i18n (GNU gettext / Flask-Babel via languages.py) ===
try:
    from languages import (
        t as lang_t,
        is_rtl,
        canon_locale as _canon,
        os_locale_tag as _os_locale_tag_raw,
        match_accept_language as _match_accept_language,
        SUPPORTED_LOCALES,
    )
except Exception:
    SUPPORTED_LOCALES = [("en", "English")]
    def lang_t(msgid: str, locale_str: str | None = None) -> str:
        return msgid
    def is_rtl(locale_str: str | None) -> bool:
        return False
    def _canon(tag: str | None) -> str:
        return "en"
    def _os_locale_tag_raw() -> str:
        return "en"
    def _match_accept_language(header_value: str | None) -> str:
        return "en"

# --- PDF (fpdf2) --- (lazy import to speed startup)
def _get_FPDF():
    """Importa fpdf2 somente quando necessÃ¡rio (rotas de recibo)."""
    try:
        from fpdf import FPDF  # fpdf2
        return FPDF
    except Exception as e:
        raise RuntimeError("DependÃªncia faltando: instale fpdf2 (pip install fpdf2).") from e


# --------------------------------------------------------------------------------------
# Paths / bootstrap
# --------------------------------------------------------------------------------------
BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))

def _resolve_templates_dir(base_dir: Path) -> Path:
    # Allow explicit override (useful for Electron portable)
    for k in ("SSM_TEMPLATES_DIR", "SSM_VIEWABLES_DIR"):
        v = os.environ.get(k)
        if v:
            p = Path(v).expanduser()
            if p.is_dir():
                return p

    required = (
        "base.html",
        "welcome.html",
        "management.html",
        "settings.html",
        "business.html",
        "app-common.js",
    )

    candidates: list[Path] = []

    # Electron can pass one of these (we try both common layouts)
    for k in ("SSM_APP_DIR", "SSM_RESOURCES_DIR"):
        v = os.environ.get(k)
        if v:
            root = Path(v).expanduser()
            candidates.extend([
                root / "viewables",
                root / "app" / "viewables",
            ])

    # Common layouts:
    # - next to server.py (base_dir/viewables)
    # - next to the app folder (base_dir.parent/viewables)  <-- electron-builder extraResources often land here
    # - current working directory (dev runs)
    candidates.extend([
        base_dir / "viewables",
        base_dir.parent / "viewables",
        Path.cwd() / "viewables",
    ])

    def has_required(p: Path) -> bool:
        try:
            return p.is_dir() and all((p / f).exists() for f in required)
        except Exception:
            return False

    for p in candidates:
        if has_required(p):
            return p

    # fallback: first existing directory
    for p in candidates:
        try:
            if p.is_dir():
                return p
        except Exception:
            pass

    return base_dir / "viewables"

TEMPLATES_DIR = _resolve_templates_dir(BASE_DIR)

with contextlib.suppress(Exception):
    print(f"[SSM] Templates dir: {TEMPLATES_DIR}", file=sys.stderr)
if IS_VERCEL:
    CONFIG_DIR = Path(os.environ.get("SSM_CONFIG_DIR", "/tmp/SimpleSalesManagement/config"))
else:
    CONFIG_DIR = Path(os.environ.get("SSM_CONFIG_DIR", str(Path.home() / ".SimpleSalesManagement")))
with contextlib.suppress(Exception):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
_BOOTSTRAP_FILE = CONFIG_DIR / "bootstrap.json"


def _posix(p: str | Path) -> str:
    try:
        return str(Path(str(p)).as_posix())
    except Exception:
        return str(p).replace("\\", "/")



# === AppData placeholder handling ===
# The UI may use a pseudo-path like "/Appdata/Local/..." to mean the user's LOCALAPPDATA.
# Never assume the OS is installed on C:. Expand using environment variables.

_APPDATA_LOCAL_RE = re.compile(r"^/*appdata/local(?:/|$)", re.IGNORECASE)

def _local_appdata_dir() -> Path:
    p = os.environ.get("LOCALAPPDATA")
    if p:
        return Path(p)
    return Path.home() / "AppData" / "Local"

def _default_appdata_ssm_data_dir() -> Path:
    return _local_appdata_dir() / "SimpleSalesManagement" / "data"

def _expand_appdata_placeholder(p) -> str:
    s = str(p or "").strip().replace("\\\\", "/").replace("\\", "/")
    if not s:
        return ""
    if _APPDATA_LOCAL_RE.match(s):
        base = str(_local_appdata_dir()).replace("\\\\", "/").replace("\\", "/").rstrip("/")
        rest = _APPDATA_LOCAL_RE.sub("", s).lstrip("/")
        return (base + "/" + rest) if rest else base
    return s

def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def _is_writable_dir(path: Path) -> bool:
    try:
        _ensure_dir(path)
        probe = path / ".ssm_write_probe"
        probe.write_text("ok", "utf-8")
        with contextlib.suppress(Exception):
            probe.unlink()
        return True
    except Exception:
        return False


def _bootstrap_data_dir() -> Path | None:
    try:
        if _BOOTSTRAP_FILE.exists():
            raw = json.loads(_BOOTSTRAP_FILE.read_text("utf-8"))
            if isinstance(raw, dict) and raw.get("data_dir"):
                val = _expand_appdata_placeholder(raw["data_dir"])
                return Path(os.path.expanduser(str(val))).resolve()
    except Exception:
        pass
    return None


def _save_bootstrap_dir(data_dir: Path) -> None:
    try:
        payload = {"data_dir": _posix(data_dir)}
        _BOOTSTRAP_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    except Exception:
        pass


def _ensure_ssm_data_dir(base: Path) -> Path:
    """
    Garante a estrutura <base>/SimpleSalesManagement/data.
    Se 'base' jÃ¡ for .../SimpleSalesManagement/data, mantÃ©m.
    """
    s = str(base).replace("\\", "/").rstrip("/").lower()
    if s.endswith("/simplesalesmanagement/data"):
        return base
    if s.endswith("/data") and "/simplesalesmanagement" in s:
        return base
    return (base / "SimpleSalesManagement" / "data")


def _choose_initial_data_dir() -> Path:
    if IS_VERCEL:
        tmp_dir = Path(os.environ.get("APP_DATA_DIR") or "/tmp/SimpleSalesManagement/data")
        with contextlib.suppress(Exception):
            _ensure_dir(tmp_dir)
        return tmp_dir

    # Prioridade:
    # 1-4) QUALQUER candidato que JÁ tenha dados (env, bootstrap, Documents, AppData, legado)
    # 5) respeita env/bootstrap explícito mesmo vazio
    # 6) fallback AppData

    signals = ("settings.json", "sales.json", "business.json", "clients.json", "filters.json")

    def _has_data(p: Path | None) -> bool:
        try:
            return bool(p) and any((p / s).exists() for s in signals)
        except Exception:
            return False

    env_dir = None
    _env = os.environ.get("APP_DATA_DIR")
    if _env:
        try:
            env_dir = Path(os.path.expanduser(_env)).resolve()
        except Exception:
            env_dir = Path(_env)

    boot = _bootstrap_data_dir()
    appdata_default = _default_appdata_ssm_data_dir().resolve()
    docs_default = (Path.home() / "Documents" / "SimpleSalesManagement" / "data").resolve()
    legacy_home = (Path.home() / "SimpleSalesManagement" / "data").resolve()

    # 1) preferir qualquer candidato que já tenha dados
    for c in (env_dir, boot, docs_default, appdata_default, legacy_home, (BASE_DIR / "data").resolve()):
        if _has_data(c) and _is_writable_dir(c):
            return c

    # 2) sem dados em lugar nenhum: respeita env, depois bootstrap
    if env_dir and _is_writable_dir(env_dir):
        return env_dir
    if boot and _is_writable_dir(boot):
        return boot

    # 3) fallback AppData
    _ensure_dir(appdata_default)
    return appdata_default


DATA_DIR = _choose_initial_data_dir()
with contextlib.suppress(Exception):
    DATA_DIR.mkdir(parents=True, exist_ok=True)

SETTINGS_FILE = DATA_DIR / "settings.json"
BUSINESS_FILE = DATA_DIR / "business.json"
SALES_FILE = DATA_DIR / "sales.json"
FILTERS_FILE = DATA_DIR / "filters.json"
CLIENTS_FILE = DATA_DIR / "clients.json"

try:
    _save_bootstrap_dir(DATA_DIR)
except Exception:
    pass


def _set_data_dir(new_dir: Path) -> None:
    global DATA_DIR, SETTINGS_FILE, BUSINESS_FILE, SALES_FILE, FILTERS_FILE, CLIENTS_FILE
    DATA_DIR = Path(new_dir).resolve()
    _ensure_dir(DATA_DIR)
    os.environ["APP_DATA_DIR"] = _posix(DATA_DIR)
    SETTINGS_FILE = DATA_DIR / "settings.json"
    BUSINESS_FILE = DATA_DIR / "business.json"
    SALES_FILE = DATA_DIR / "sales.json"
    FILTERS_FILE = DATA_DIR / "filters.json"
    CLIENTS_FILE = DATA_DIR / "clients.json"
    _save_bootstrap_dir(DATA_DIR)


def _iter_known_jsons(folder: Path):
    names = [
        "business.json", "sale.json", "sales.json",
        "clients.json", "settings.json", "prefs.json",
        "filters.json"
    ]
    for n in names:
        p = folder / n
        if p.exists():
            yield p
    seen = set(names)
    for p in folder.glob("*.json"):
        if p.name not in seen:
            yield p


def _migrate_data_dir_to(base_choice: str | Path) -> Path:
    old_dir = DATA_DIR
    base_choice = _expand_appdata_placeholder(base_choice)
    base_in = Path(os.path.expanduser(str(base_choice))).resolve()
    target = _ensure_ssm_data_dir(base_in)
    # Never allow a read-only target (e.g., Program Files). Fall back to LOCALAPPDATA.
    if not _is_writable_dir(target):
        target = _default_appdata_ssm_data_dir().resolve()
    _ensure_dir(target)

    if target.resolve() != old_dir.resolve():
        for src in _iter_known_jsons(old_dir):
            dst = target / src.name
            try:
                if dst.exists():
                    with contextlib.suppress(Exception):
                        dst.replace(dst.with_suffix(dst.suffix + ".bak"))
                shutil.move(str(src), str(dst))
            except Exception:
                pass

    _set_data_dir(target)
    return target


# --------------------------------------------------------------------------------------
# Flask app
# --------------------------------------------------------------------------------------
app = Flask(__name__, template_folder=str(TEMPLATES_DIR))
app.teardown_appcontext(_pg.close_request_conn)

# --------------------------------------------------------------------------------------
# Autenticacao (Cloud/PostgreSQL) e trava de sessao local (offline)
# --------------------------------------------------------------------------------------
_SESSION_TOKEN = os.environ.get("APP_SESSION_TOKEN", "").strip()
_SESSION_TOKEN_FROM_ENV = bool(_SESSION_TOKEN)
if not _SESSION_TOKEN:
    _SESSION_TOKEN = secrets.token_urlsafe(24)
_AUTH_COOKIE = "ssm_auth"

_SECRET_KEY_ENV = (os.environ.get("SECRET_KEY") or os.environ.get("FLASK_SECRET_KEY") or "").strip()
app.secret_key = _SECRET_KEY_ENV or _SESSION_TOKEN
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = IS_VERCEL
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
app.config["WTF_CSRF_TIME_LIMIT"] = None
app.config["WTF_CSRF_SSL_STRICT"] = False

csrf = CSRFProtect(app)


def _client_ip() -> str:
    xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return xff or (request.headers.get("X-Real-IP") or "").strip() or (request.remote_addr or "127.0.0.1")


limiter = Limiter(
    key_func=_client_ip,
    app=app,
    storage_uri="memory://",
    headers_enabled=True,
)


def _hit_rate_limit(scope: str, ident: str, limit: int, window_sec: float) -> tuple[bool, int]:
    """Cross-instance rate limiting backed by PostgreSQL when cloud DB is active."""
    if not _use_postgres():
        return True, 0
    try:
        bucket = f"{scope}:{(ident or '').strip().lower()}"
        return _pg.check_rate_limit(bucket, int(limit), float(window_sec))
    except Exception:
        return True, 0


@app.errorhandler(CSRFError)
def _handle_csrf_error(err):
    msg = _t("Session expired. Please reload the page and try again.")
    if _wants_json_response():
        return jsonify({"ok": False, "error": msg}), 400
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>SSM</title></head>"
        f"<body style='font-family:system-ui;padding:32px;background:#141716;color:#f3f4f6'>"
        f"<p>{msg}</p><p><a href='{request.path or '/'}' style='color:#16a34a'>&larr; { _t('Reload') }</a></p></body></html>",
        400,
    )


@app.errorhandler(429)
def _handle_rate_limit_error(err):
    _audit_log("WARN", "http", f"Rate limit 429 on {request.method} {request.path}")
    msg = _t("Too many attempts. Please wait a moment and try again.")
    if _wants_json_response():
        return jsonify({"ok": False, "error": msg}), 429
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>SSM</title></head>"
        f"<body style='font-family:system-ui;padding:32px;background:#141716;color:#f3f4f6'>"
        f"<p>{msg}</p><p><a href='{request.path or '/'}' style='color:#16a34a'>&larr; { _t('Back') }</a></p></body></html>",
        429,
    )


@app.errorhandler(500)
def _handle_server_error(err):
    _audit_log("ERROR", "error", f"500 on {request.method} {request.path}: {str(err)[:300]}")
    if _wants_json_response():
        return jsonify({"ok": False, "error": _t("Internal server error.")}), 500
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>SSM</title></head>"
        f"<body style='font-family:system-ui;padding:32px;background:#1b1c1e;color:#dadbdd'>"
        f"<p>{_t('Internal server error.')}</p><p><a href='/' style='color:#39a55a'>&larr; {_t('Back')}</a></p></body></html>",
        500,
    )

if (not _is_cloud_mode()) and (not _SESSION_TOKEN_FROM_ENV):
    app.logger.warning(
        "APP_SESSION_TOKEN nao definido no ambiente; token de sessao sorteado "
        "para esta execucao: %s (use ?k=<token> na primeira navegacao)",
        _SESSION_TOKEN,
    )

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PUBLIC_ENDPOINTS = {
    "home",
    "landing_page",
    "login_page",
    "register_page",
    "verify_email_page",
    "resend_verify_code",
    "verify_login_page",
    "resend_login_code",
    "logout",
    "app_common_js",
    "altcha_widget_js",
    "captcha_challenge",
    "i18n_set",
    "health_check",
    "favicon",
    "app_icon",
    "app_icon_png",
}


def _safe_next_url(raw: str | None) -> str:
    nxt = (raw or "").strip()
    if nxt.startswith("/") and not nxt.startswith("//") and not nxt.startswith("/\\"):
        return nxt
    return url_for("home")


_MEM_LOGS: deque[dict] = deque(maxlen=250)
_MEM_LOG_SEQ = 0
_IN_AUDIT_LOG = False


def _audit_log(
    level: str,
    category: str,
    message: str,
    actor: str | None = None,
    meta: dict | None = None,
) -> None:
    global _MEM_LOG_SEQ, _IN_AUDIT_LOG
    if _IN_AUDIT_LOG:
        return
    _IN_AUDIT_LOG = True
    try:
        lvl = str(level or "INFO").strip().upper()[:12]
        cat = str(category or "system").strip().lower()[:24]
        msg = str(message or "").strip()[:1000]
        if not msg:
            return
        act = str(actor or "").strip()
        if not act and has_request_context():
            try:
                u = getattr(g, "_ssm_current_user", None)
                act = str((u or {}).get("email") or _client_ip())
            except Exception:
                act = ""
        m = meta if isinstance(meta, dict) else {}
        now_iso = datetime.now(timezone.utc).isoformat()
        _MEM_LOG_SEQ += 1
        entry = {
            "id": _MEM_LOG_SEQ,
            "created_at": now_iso,
            "level": lvl,
            "category": cat,
            "actor": act[:160],
            "message": msg,
            "meta": m,
        }
        _MEM_LOGS.append(entry)
        if _use_postgres():
            with contextlib.suppress(Exception):
                db_id = _pg.append_app_log(lvl, cat, msg, actor=act, meta=m)
                if db_id:
                    entry["id"] = db_id
    except Exception:
        pass
    finally:
        _IN_AUDIT_LOG = False


class _SSMAppLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if _IN_AUDIT_LOG:
            return
        try:
            if record.levelno < logging.WARNING:
                return
            lvl = "ERROR" if record.levelno >= logging.ERROR else "WARN"
            msg = self.format(record) if self.formatter else record.getMessage()
            _audit_log(lvl, "error" if lvl == "ERROR" else "system", msg[:900])
        except Exception:
            pass


if not any(isinstance(h, _SSMAppLogHandler) for h in app.logger.handlers):
    _ssm_log_handler = _SSMAppLogHandler()
    _ssm_log_handler.setLevel(logging.WARNING)
    app.logger.addHandler(_ssm_log_handler)


def _current_user() -> dict | None:
    if not has_request_context():
        return None
    if not _use_postgres():
        return None
    if hasattr(g, "_ssm_current_user_loaded"):
        return getattr(g, "_ssm_current_user", None)
    g._ssm_current_user_loaded = True
    uid = session.get("user_id")
    if not uid:
        g._ssm_current_user = None
        return None
    try:
        user = _pg.get_user_by_id(int(uid))
    except Exception:
        user = None
    if not user or (user.get("is_blocked") and not user.get("is_root_admin")):
        session.pop("user_id", None)
        g._ssm_current_user = None
        return None
    g._ssm_current_user = user
    # Throttled last_seen_at touch (every 5 minutes)
    try:
        now_ts = _time.time()
        last_touch = float(session.get("_ls_ts") or 0)
        if now_ts - last_touch >= 300.0:
            _pg.touch_user_last_seen(int(user["id"]))
            session["_ls_ts"] = now_ts
    except Exception:
        pass
    return user


def _current_user_id() -> int | None:
    u = _current_user()
    return int(u["id"]) if u and u.get("id") is not None else None


def _is_admin_user(user: dict | None = None) -> bool:
    if not _is_cloud_mode():
        # Local non-Postgres dev mode (protected by session token)
        return True
    u = user if user is not None else _current_user()
    if not u:
        return False
    if u.get("is_blocked") and not u.get("is_root_admin"):
        return False
    return bool(u.get("is_admin") or _pg.is_root_admin(u.get("email")))


def _require_admin():
    """Guard for /admin and /api/admin/*. Returns a Flask response if denied, else None."""
    if not _is_cloud_mode():
        return None
    u = _current_user()
    if u is None:
        if _wants_json_response():
            return jsonify({"ok": False, "error": _t("Authentication required."), "redirect": url_for("login_page")}), 401
        nxt = request.full_path.rstrip("?")
        return redirect(url_for("login_page", next=nxt))
    if not _is_admin_user(u):
        _audit_log("WARN", "admin", f"Denied admin access to {request.path}", actor=u.get("email"))
        if _wants_json_response():
            return jsonify({"ok": False, "error": _t("Forbidden.")}), 403
        abort(404)
    return None


def _wants_json_response() -> bool:
    p = request.path or ""
    if p.startswith(("/api/", "/data/", "/sales/delete/", "/sales/update/", "/sales/export_csv", "/clients/delete/", "/clients/update/", "/clients/export_csv", "/all/delete", "/combined/delete", "/receipt/")):
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept and "text/html" not in accept


@app.before_request
def _require_session_token():
    ep = request.endpoint or ""
    if ep in ("health_check", "app_common_js", "altcha_widget_js", "captcha_challenge"):
        return None

    if _is_cloud_mode():
        # Na nuvem (Vercel/PostgreSQL), o acesso e protegido pela tela de login.
        if ep in _PUBLIC_ENDPOINTS:
            return None
        if not _use_postgres():
            if _wants_json_response():
                return jsonify({"ok": False, "error": _t("Database not configured."), "redirect": url_for("login_page")}), 503
            return redirect(url_for("login_page"))
        if _current_user() is None:
            if _wants_json_response():
                return jsonify({"ok": False, "error": _t("Authentication required."), "redirect": url_for("login_page")}), 401
            nxt = request.full_path.rstrip("?")
            return redirect(url_for("login_page", next=nxt))
        return None

    # Local development fallback (when DATABASE_URL is not set): keep session token lock
    got = (request.cookies.get(_AUTH_COOKIE)
           or request.headers.get("X-SSM-Token")
           or request.args.get("k")
           or "")
    if secrets.compare_digest(str(got), _SESSION_TOKEN):
        g._ssm_need_cookie = (request.cookies.get(_AUTH_COOKIE) != _SESSION_TOKEN)
        return None
    return ("Forbidden", 403, {"Content-Type": "text/plain; charset=utf-8"})


@app.after_request
def _grant_session_cookie(resp):
    try:
        if getattr(g, "_ssm_need_cookie", False):
            resp.set_cookie(_AUTH_COOKIE, _SESSION_TOKEN,
                            httponly=True, samesite="Strict", path="/")
    except Exception:
        pass
    return resp


@app.get("/health", endpoint="health_check")
def health_check():
    db_ok = False
    if _use_postgres():
        try:
            _pg.ensure_schema()
            db_ok = True
        except Exception as e:
            app.logger.warning("health_check db error: %s", e)
    return jsonify({
        "ok": True,
        "cloud": _is_cloud_mode(),
        "postgres_configured": _use_postgres(),
        "postgres_ready": db_ok,
        "email_configured": _mailer.is_email_configured(),
    })


def _find_app_ico() -> Path | None:
    for cand in (
        BASE_DIR / "app.ico",
        TEMPLATES_DIR.parent / "app.ico",
        Path.cwd() / "app.ico",
    ):
        if cand.is_file():
            return cand
    return None


_ICO_PNG_CACHE: dict[int, bytes] = {}
_ICO_ROUNDED_CACHE: bytes | None = None


def _render_rounded_icon_image(target_size: int = 256):
    """Load app.ico and apply smooth anti-aliased rounded corners (22% radius)."""
    ico = _find_app_ico()
    if not ico:
        return None
    try:
        from PIL import Image, ImageDraw
        with Image.open(ico) as src:
            # Pick highest-res frame from app.ico for crisp downsampling
            base = src.convert("RGBA")
        # Supersample at 4x (min 512px) for smooth anti-aliased corner mask
        work = max(target_size * 4, 512)
        if base.size != (work, work):
            base = base.resize((work, work), Image.LANCZOS)

        radius = int(round(work * 0.22))
        mask = Image.new("L", (work, work), 0)
        draw = ImageDraw.Draw(mask)
        draw.rounded_rectangle((0, 0, work - 1, work - 1), radius=radius, fill=255)

        alpha = base.getchannel("A")
        # Combine existing alpha with rounded-corner mask
        from PIL import ImageChops
        combined_alpha = ImageChops.multiply(alpha, mask)
        base.putalpha(combined_alpha)

        if target_size != work:
            base = base.resize((target_size, target_size), Image.LANCZOS)
        return base
    except Exception:
        return None


def _extract_ico_png(target_size: int = 256) -> bytes | None:
    if target_size in _ICO_PNG_CACHE:
        return _ICO_PNG_CACHE[target_size]
    im = _render_rounded_icon_image(target_size)
    if im is not None:
        try:
            import io
            buf = io.BytesIO()
            im.save(buf, format="PNG", optimize=True)
            data = buf.getvalue()
            _ICO_PNG_CACHE[target_size] = data
            return data
        except Exception:
            pass
    # Fallback to raw PNG frame inside app.ico if Pillow is unavailable
    ico = _find_app_ico()
    if not ico:
        return None
    try:
        import struct
        raw = ico.read_bytes()
        if len(raw) >= 6:
            _res, typ, count = struct.unpack_from("<HHH", raw, 0)
            if typ == 1 and count > 0:
                best_png: bytes | None = None
                best_diff = 10**9
                for i in range(count):
                    off_entry = 6 + i * 16
                    if off_entry + 16 > len(raw):
                        break
                    w, h, _c, _r, _p, _bpp, sz, off = struct.unpack_from("<BBBBHHII", raw, off_entry)
                    dim = w or 256
                    chunk = raw[off : off + sz]
                    if chunk.startswith(b"\x89PNG\r\n\x1a\n"):
                        diff = abs(dim - target_size)
                        if diff < best_diff:
                            best_diff = diff
                            best_png = chunk
                if best_png:
                    _ICO_PNG_CACHE[target_size] = best_png
                    return best_png
    except Exception:
        pass
    return None


def _build_rounded_ico() -> bytes | None:
    global _ICO_ROUNDED_CACHE
    if _ICO_ROUNDED_CACHE is not None:
        return _ICO_ROUNDED_CACHE
    im = _render_rounded_icon_image(256)
    if im is not None:
        try:
            import io
            buf = io.BytesIO()
            im.save(buf, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
            _ICO_ROUNDED_CACHE = buf.getvalue()
            return _ICO_ROUNDED_CACHE
        except Exception:
            pass
    ico = _find_app_ico()
    return ico.read_bytes() if ico else None


@app.get("/favicon.ico", endpoint="favicon")
@app.get("/assets/app.ico", endpoint="app_icon")
def serve_app_ico():
    data = _build_rounded_ico()
    if not data:
        abort(404)
    resp = make_response(data)
    resp.headers["Content-Type"] = "image/x-icon"
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.get("/assets/app-icon.png", endpoint="app_icon_png")
def serve_app_icon_png():
    try:
        sz = int(request.args.get("size") or 256)
    except Exception:
        sz = 256
    if sz not in (16, 24, 32, 48, 64, 128, 256):
        sz = 256
    data = _extract_ico_png(sz)
    if not data:
        abort(404)
    resp = make_response(data)
    resp.headers["Content-Type"] = "image/png"
    resp.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
    return resp


@app.get("/assets/altcha-widget.js", endpoint="altcha_widget_js")
def altcha_widget_js():
    resp = make_response(send_from_directory(TEMPLATES_DIR, "altcha-widget.js"))
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
    return resp


@app.get("/api/captcha/challenge", endpoint="captcha_challenge")
@limiter.limit("30 per minute")
def captcha_challenge():
    ch = _captcha.create_challenge(str(app.secret_key))
    resp = jsonify(ch)
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


def _verify_request_captcha() -> bool:
    payload = request.form.get("altcha") or ""
    consume_fn = _pg.consume_captcha_challenge if _use_postgres() else None
    ok, _reason = _captcha.verify_solution(payload, str(app.secret_key), consume_fn=consume_fn)
    return ok


def _hash_verify_code(email: str, code: str) -> str:
    msg = f"ssm-email-verify:{(email or '').strip().lower()}:{(code or '').strip()}".encode("utf-8")
    return hmac.new(str(app.secret_key).encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _hash_login_code(email: str, code: str) -> str:
    msg = f"ssm-login-verify:{(email or '').strip().lower()}:{(code or '').strip()}".encode("utf-8")
    return hmac.new(str(app.secret_key).encode("utf-8"), msg, hashlib.sha256).hexdigest()


@app.route("/login", methods=["GET", "POST"], endpoint="login_page")
@limiter.limit("12 per 5 minutes", methods=["POST"])
def login_page():
    if _use_postgres() and _current_user() is not None:
        return redirect(_safe_next_url(request.args.get("next")))

    nxt = request.values.get("next") or ""
    error = None
    email_val = ""

    if request.method == "POST":
        email_val = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        ip_ok, _ = _hit_rate_limit("login_ip", _client_ip(), 12, 300.0)
        em_ok, _ = _hit_rate_limit("login_email", email_val or _client_ip(), 8, 300.0) if ip_ok else (False, 0)
        if not (ip_ok and em_ok):
            error = _t("Too many attempts. Please wait a moment and try again.")
        elif not _use_postgres():
            error = _t("Database not configured yet.")
        elif not _verify_request_captcha():
            error = _t("Please complete the human verification.")
        elif not email_val or not password:
            error = _t("Invalid email or password.")
        else:
            try:
                user = _pg.get_user_by_email(email_val)
                if user and check_password_hash(user["password_hash"], password):
                    if user.get("is_blocked") and not user.get("is_root_admin"):
                        _audit_log("WARN", "auth", f"Blocked login attempt for {email_val}", actor=email_val)
                        error = _t("This account has been suspended.")
                    elif not _mailer.is_email_configured():
                        error = _t("Email delivery is not configured yet.")
                    else:
                        code = f"{secrets.randbelow(1_000_000):06d}"
                        code_hash = _hash_login_code(email_val, code)
                        now = _time.time()
                        _pg.upsert_pending_login(
                            email=email_val,
                            user_id=int(user["id"]),
                            code_hash=code_hash,
                            expires_at=now + 900.0,
                            sent_at=now,
                            next_url=nxt,
                        )
                        sent_ok, send_err = _mailer.send_login_code(
                            email_val, code, user_name=user.get("name") or "", t_fn=_t
                        )
                        if not sent_ok:
                            with contextlib.suppress(Exception):
                                _pg.delete_pending_login(email_val)
                            _audit_log("ERROR", "auth", f"Failed to send login code to {email_val}: {send_err}", actor=email_val)
                            error = send_err or _t("Failed to send verification email.")
                        else:
                            _audit_log("AUTH", "auth", f"Login verification code sent to {email_val}", actor=email_val)
                            session["pending_login_email"] = email_val
                            return redirect(url_for("verify_login_page"))
                else:
                    _audit_log("WARN", "auth", f"Failed login attempt for {email_val}", actor=email_val)
                    error = _t("Invalid email or password.")
            except Exception as e:
                app.logger.exception("login failed")
                error = str(e)

    return render_template(
        "login.html",
        auth_mode="login",
        error=error,
        email=email_val,
        name="",
        next_url=nxt,
    )


@app.route("/verify-login", methods=["GET", "POST"], endpoint="verify_login_page")
@limiter.limit("12 per 5 minutes", methods=["POST"])
def verify_login_page():
    if _use_postgres() and _current_user() is not None:
        return redirect(url_for("home"))

    email_val = (session.get("pending_login_email") or request.values.get("email") or "").strip().lower()
    if not email_val or not _use_postgres():
        return redirect(url_for("login_page"))

    pending = _pg.get_pending_login(email_val)
    if not pending:
        session.pop("pending_login_email", None)
        return redirect(url_for("login_page"))

    error = None
    notice = None
    if request.args.get("resent") == "1":
        notice = _t("A new verification code has been sent to your email.")
    elif request.args.get("cooldown") == "1":
        error = _t("Please wait a few seconds before requesting a new code.")

    if request.method == "POST":
        raw_code = re.sub(r"\D+", "", request.form.get("code") or "")
        now = _time.time()
        rl_ok, _ = _hit_rate_limit("verify_login_ip", _client_ip(), 12, 300.0)
        if not rl_ok:
            error = _t("Too many attempts. Please wait a moment and try again.")
        elif float(pending["expires_at"]) < now:
            error = _t("Verification code expired. Please request a new code.")
        elif int(pending["attempts"]) >= 5:
            error = _t("Too many invalid attempts. Please request a new code.")
        elif len(raw_code) != 6 or not hmac.compare_digest(_hash_login_code(email_val, raw_code), pending["code_hash"]):
            _pg.increment_pending_login_attempts(email_val)
            error = _t("Invalid verification code.")
        else:
            try:
                user = _pg.get_user_by_id(int(pending["user_id"]))
                _pg.delete_pending_login(email_val)
                if not user:
                    session.pop("pending_login_email", None)
                    return redirect(url_for("login_page"))
                if user.get("is_blocked") and not user.get("is_root_admin"):
                    session.pop("pending_login_email", None)
                    _audit_log("WARN", "auth", f"Blocked login verification for {email_val}", actor=email_val)
                    error = _t("This account has been suspended.")
                else:
                    nxt_target = pending.get("next_url") or ""
                    session.clear()
                    session["user_id"] = int(user["id"])
                    session["_ls_ts"] = _time.time()
                    session.permanent = True
                    with contextlib.suppress(Exception):
                        _pg.touch_user_last_seen(int(user["id"]))
                    _audit_log("AUTH", "auth", f"Signed in: {user['email']} (id={user['id']})", actor=user["email"])
                    return redirect(_safe_next_url(nxt_target))
            except Exception as e:
                app.logger.exception("verify_login failed")
                error = str(e)

    return render_template(
        "verify_email.html",
        verify_mode="login",
        email=email_val,
        error=error,
        notice=notice,
    )


@app.post("/verify-login/resend", endpoint="resend_login_code")
@limiter.limit("4 per 10 minutes")
def resend_login_code():
    email_val = (session.get("pending_login_email") or request.form.get("email") or "").strip().lower()
    if not email_val or not _use_postgres():
        return redirect(url_for("login_page"))

    rl_ok, _ = _hit_rate_limit("resend_login", email_val or _client_ip(), 4, 600.0)
    if not rl_ok:
        return redirect(url_for("verify_login_page", cooldown="1"))

    pending = _pg.get_pending_login(email_val)
    if not pending:
        return redirect(url_for("login_page"))

    now = _time.time()
    if now - float(pending.get("sent_at") or 0) < 30.0:
        return redirect(url_for("verify_login_page", cooldown="1"))

    user = _pg.get_user_by_id(int(pending["user_id"]))
    if not user:
        _pg.delete_pending_login(email_val)
        session.pop("pending_login_email", None)
        return redirect(url_for("login_page"))

    code = f"{secrets.randbelow(1_000_000):06d}"
    code_hash = _hash_login_code(email_val, code)
    _pg.upsert_pending_login(
        email=email_val,
        user_id=int(user["id"]),
        code_hash=code_hash,
        expires_at=now + 900.0,
        sent_at=now,
        next_url=pending.get("next_url") or "",
    )
    sent_ok, send_err = _mailer.send_login_code(
        email_val, code, user_name=user.get("name") or "", t_fn=_t
    )
    if not sent_ok:
        return render_template(
            "verify_email.html",
            verify_mode="login",
            email=email_val,
            error=send_err or _t("Failed to send verification email."),
            notice=None,
        )
    return redirect(url_for("verify_login_page", resent="1"))


@app.route("/register", methods=["GET", "POST"], endpoint="register_page")
@limiter.limit("6 per 10 minutes", methods=["POST"])
def register_page():
    if _use_postgres() and _current_user() is not None:
        return redirect(_safe_next_url(request.args.get("next")))

    nxt = request.values.get("next") or ""
    error = None
    email_val = ""
    name_val = ""

    if request.method == "POST":
        name_val = (request.form.get("name") or "").strip()
        email_val = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""

        rl_ok, _ = _hit_rate_limit("register_ip", _client_ip(), 6, 600.0)
        if not rl_ok:
            error = _t("Too many attempts. Please wait a moment and try again.")
        elif not _use_postgres():
            error = _t("Database not configured yet.")
        elif not _verify_request_captcha():
            error = _t("Please complete the human verification.")
        elif not _EMAIL_RE.match(email_val):
            error = _t("Please enter a valid email address.")
        elif len(password) < 6:
            error = _t("Password must be at least 6 characters.")
        elif password != confirm:
            error = _t("Passwords do not match.")
        else:
            try:
                if _pg.get_user_by_email(email_val):
                    error = _t("An account with this email already exists.")
                elif not _mailer.is_email_configured():
                    error = _t("Email delivery is not configured yet.")
                else:
                    code = f"{secrets.randbelow(1_000_000):06d}"
                    pw_hash = generate_password_hash(password)
                    code_hash = _hash_verify_code(email_val, code)
                    now = _time.time()
                    _pg.upsert_pending_registration(
                        email=email_val,
                        name=name_val,
                        password_hash=pw_hash,
                        code_hash=code_hash,
                        expires_at=now + 900.0,
                        sent_at=now,
                    )
                    sent_ok, send_err = _mailer.send_verification_code(
                        email_val, code, user_name=name_val, t_fn=_t
                    )
                    if not sent_ok:
                        with contextlib.suppress(Exception):
                            _pg.delete_pending_registration(email_val)
                        _audit_log("ERROR", "auth", f"Failed to send signup verification email to {email_val}: {send_err}", actor=email_val)
                        error = send_err or _t("Failed to send verification email.")
                    else:
                        _audit_log("AUTH", "account", f"Registration code sent to {email_val}", actor=email_val)
                        session["pending_verify_email"] = email_val
                        return redirect(url_for("verify_email_page"))
            except Exception as e:
                app.logger.exception("register failed")
                error = str(e)

    return render_template(
        "login.html",
        auth_mode="register",
        error=error,
        email=email_val,
        name=name_val,
        next_url=nxt,
    )


@app.route("/verify-email", methods=["GET", "POST"], endpoint="verify_email_page")
@limiter.limit("12 per 5 minutes", methods=["POST"])
def verify_email_page():
    if _use_postgres() and _current_user() is not None:
        return redirect(url_for("home"))

    email_val = (session.get("pending_verify_email") or request.values.get("email") or "").strip().lower()
    if not email_val or not _use_postgres():
        return redirect(url_for("register_page"))

    pending = _pg.get_pending_registration(email_val)
    if not pending:
        session.pop("pending_verify_email", None)
        return redirect(url_for("register_page"))

    error = None
    notice = None
    if request.args.get("resent") == "1":
        notice = _t("A new verification code has been sent to your email.")
    elif request.args.get("cooldown") == "1":
        error = _t("Please wait a few seconds before requesting a new code.")

    if request.method == "POST":
        raw_code = re.sub(r"\D+", "", request.form.get("code") or "")
        now = _time.time()
        rl_ok, _ = _hit_rate_limit("verify_email_ip", _client_ip(), 12, 300.0)
        if not rl_ok:
            error = _t("Too many attempts. Please wait a moment and try again.")
        elif float(pending["expires_at"]) < now:
            error = _t("Verification code expired. Please request a new code.")
        elif int(pending["attempts"]) >= 5:
            error = _t("Too many invalid attempts. Please request a new code.")
        elif len(raw_code) != 6 or not hmac.compare_digest(_hash_verify_code(email_val, raw_code), pending["code_hash"]):
            _pg.increment_pending_attempts(email_val)
            error = _t("Invalid verification code.")
        else:
            try:
                existing = _pg.get_user_by_email(email_val)
                if existing:
                    _pg.delete_pending_registration(email_val)
                    session.pop("pending_verify_email", None)
                    error = _t("An account with this email already exists.")
                else:
                    user = _pg.create_user(email_val, pending["name"], pending["password_hash"])
                    _pg.delete_pending_registration(email_val)
                    session.clear()
                    session["user_id"] = int(user["id"])
                    session["_ls_ts"] = _time.time()
                    session.permanent = True
                    _audit_log("AUTH", "account", f"New account created: {user['email']} (id={user['id']})", actor=user["email"])
                    return redirect(url_for("welcome"))
            except Exception as e:
                app.logger.exception("verify_email failed")
                error = str(e)

    return render_template(
        "verify_email.html",
        email=email_val,
        error=error,
        notice=notice,
    )


@app.post("/verify-email/resend", endpoint="resend_verify_code")
@limiter.limit("4 per 10 minutes")
def resend_verify_code():
    email_val = (session.get("pending_verify_email") or request.form.get("email") or "").strip().lower()
    if not email_val or not _use_postgres():
        return redirect(url_for("register_page"))

    rl_ok, _ = _hit_rate_limit("resend_verify", email_val or _client_ip(), 4, 600.0)
    if not rl_ok:
        return redirect(url_for("verify_email_page", cooldown="1"))

    pending = _pg.get_pending_registration(email_val)
    if not pending:
        return redirect(url_for("register_page"))

    now = _time.time()
    if now - float(pending.get("sent_at") or 0) < 30.0:
        return redirect(url_for("verify_email_page", cooldown="1"))

    code = f"{secrets.randbelow(1_000_000):06d}"
    code_hash = _hash_verify_code(email_val, code)
    _pg.upsert_pending_registration(
        email=email_val,
        name=pending["name"],
        password_hash=pending["password_hash"],
        code_hash=code_hash,
        expires_at=now + 900.0,
        sent_at=now,
    )
    sent_ok, send_err = _mailer.send_verification_code(
        email_val, code, user_name=pending["name"], t_fn=_t
    )
    if not sent_ok:
        return render_template(
            "verify_email.html",
            email=email_val,
            error=send_err or _t("Failed to send verification email."),
            notice=None,
        )
    return redirect(url_for("verify_email_page", resent="1"))


@app.route("/logout", methods=["GET", "POST"], endpoint="logout")
def logout():
    u = _current_user()
    if u:
        _audit_log("AUTH", "auth", f"Signed out: {u.get('email')}", actor=u.get("email"))
    session.clear()
    if _is_cloud_mode():
        return redirect(url_for("login_page"))
    return redirect(url_for("home"))
# --------------------------------------------------------------------------------------
# TEMP BIN (download token) â€” usado para exportar XLSX/PDF sem gravar em disco
# --------------------------------------------------------------------------------------
_TEMP_BIN: dict[str, tuple[bytes, str, str, float]] = {}


def _bin_put(b: bytes, filename: str, mime: str, ttl: int = 600) -> str:
    token = str(uuid4())
    exp = _time.time() + float(ttl)
    if _use_postgres():
        try:
            _pg.put_temp_download(token, _current_user_id(), filename, mime, b, exp)
            return token
        except Exception as e:
            app.logger.warning("pg put_temp_download fallback: %s", e)
    _TEMP_BIN[token] = (b, filename, mime, exp)
    return token


def _bin_peek(token: str):
    if _use_postgres():
        try:
            hit = _pg.peek_temp_download(token, _current_user_id())
            if hit is not None:
                return hit
        except Exception as e:
            app.logger.warning("pg peek_temp_download fallback: %s", e)
    v = _TEMP_BIN.get(token)
    if not v:
        return None
    if v[3] < _time.time():
        _TEMP_BIN.pop(token, None)
        return None
    return v


def _bin_gc():
    if _use_postgres():
        with contextlib.suppress(Exception):
            _pg.gc_temp_downloads()
    now = _time.time()
    for k, v in list(_TEMP_BIN.items()):
        if v[3] < now:
            _TEMP_BIN.pop(k, None)


@app.get("/assets/app-common.js")
def app_common_js():
    resp = make_response(send_from_directory(TEMPLATES_DIR, "app-common.js"))
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
    return resp


@app.get("/download/<token>")
def download_token(token: str):
    _bin_gc()
    v = _bin_peek(token)
    if not v:
        abort(404)
    b, fn, mime, _ = v
    resp = make_response(b)
    resp.headers["Content-Type"] = mime
    resp.headers["Content-Disposition"] = f'attachment; filename="{fn}"'
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp




# --------------------------------------------------------------------------------------
# i18n / locale selection
# --------------------------------------------------------------------------------------
# _canon() (canonicalização 'en' / 'en_US' / 'pt_BR', mantendo 'auto') vem de
# languages.py -- imported at top of file.


def _safe_locale(tag: str | None = None) -> str:
    c = _canon(tag)
    if c == "auto":
        return "en"
    try:
        Locale.parse(c)
        return c
    except Exception:
        return "en"


_LANG_COOKIE = "ssm_lang"
_LANG_MANUAL_COOKIE = "ssm_lang_manual"


def _best_accept() -> str:
    if not has_request_context():
        return "en"
    h = request.headers.get("Accept-Language", "") or ""
    country = (
        request.headers.get("X-Vercel-IP-Country")
        or request.headers.get("CF-IPCountry")
        or ""
    ).strip()
    return _safe_locale(_match_accept_language(h, country or None))


def _os_locale_tag() -> str:
    try:
        return _safe_locale(_os_locale_tag_raw())
    except Exception:
        return "en"


def _machine_locale() -> str:
    """Detect the user's machine/browser language.

    - In web/cloud mode (Vercel): reads Accept-Language + X-Vercel-IP-Country
      (so English-UI browsers on non-English machines still adapt automatically
      until the user explicitly picks another language).
    - In local mode: prefers explicit non-English Accept-Language, otherwise
      uses the local OS locale.
    """
    if has_request_context():
        h = (request.headers.get("Accept-Language") or "").strip()
        country = (
            request.headers.get("X-Vercel-IP-Country")
            or request.headers.get("CF-IPCountry")
            or ""
        ).strip()
        if IS_VERCEL:
            if h or country:
                return _safe_locale(_match_accept_language(h, country or None))
            return "en"
        if h:
            matched = _safe_locale(_match_accept_language(h, country or None))
            if matched != "en":
                return matched
            os_loc = _os_locale_tag()
            # If the request did not explicitly prefer only English or came from local browser,
            # respect Accept-Language when explicit, else OS locale.
            return matched if matched else os_loc
    if not IS_VERCEL:
        return _os_locale_tag()
    return "en"


_DEFAULT_SETTINGS = {
    "preferred_locale": "auto",
    "theme_mode": "auto",
    "data_dir": _posix(DATA_DIR),
    "explorer_dir": _posix(Path.home() / "Documents"),
    "pdf_dir": _posix(Path.home() / "Documents"),
    "setup_done": False,
}


def _load_settings() -> dict:
    if _use_postgres():
        uid = _current_user_id()
        if uid is None:
            return dict(_DEFAULT_SETTINGS)
        try:
            return _pg.load_settings(uid, _DEFAULT_SETTINGS)
        except Exception as e:
            print("[SETTINGS] pg load fail:", e)
            return dict(_DEFAULT_SETTINGS)
    try:
        if SETTINGS_FILE.exists():
            raw = json.loads(SETTINGS_FILE.read_text("utf-8"))
            if isinstance(raw, dict):
                out = dict(_DEFAULT_SETTINGS)
                out.update(raw)
                out["data_dir"] = _posix(out.get("data_dir") or _DEFAULT_SETTINGS["data_dir"])
                out["explorer_dir"] = _posix(out.get("explorer_dir") or _DEFAULT_SETTINGS["explorer_dir"])
                out["pdf_dir"] = _posix(out.get("pdf_dir") or out["explorer_dir"])
                out["setup_done"] = bool(out.get("setup_done"))
                # Expand AppData placeholder (e.g. "/Appdata/Local/..." -> "%LOCALAPPDATA%/...")
                try:
                    out['data_dir'] = _posix(_expand_appdata_placeholder(out.get('data_dir', '')))
                except Exception:
                    pass
                return out
    except Exception as e:
        print("[SETTINGS] load fail:", e)
    return dict(_DEFAULT_SETTINGS)


def _save_settings(obj: dict) -> None:
    if _use_postgres():
        uid = _current_user_id()
        if uid is None:
            return
        try:
            _pg.save_settings(uid, obj)
        except Exception as e:
            print("[SETTINGS] pg write fail:", e)
        return
    try:
        d = dict(obj)
        for k in ("data_dir", "explorer_dir", "pdf_dir"):
            if k in d and d[k]:
                d[k] = _posix(d[k])
        tmp = SETTINGS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(SETTINGS_FILE)
    except Exception as e:
        print("[SETTINGS] write fail:", e)


babel = Babel()


app.config["BABEL_TRANSLATION_DIRECTORIES"] = str(BASE_DIR / "translations")


def _user_has_manual_lang() -> bool:
    if not has_request_context():
        return False
    if (request.args.get("lang") or "").strip():
        return True
    if request.cookies.get(_LANG_MANUAL_COOKIE) == "1":
        c = (request.cookies.get(_LANG_COOKIE) or "").strip()
        if c and c.lower() != "auto":
            return True
    try:
        if (not _is_cloud_mode()) or (_current_user() is not None):
            s = _load_settings()
            pref = (s.get("preferred_locale") or "auto").strip()
            if pref and pref.lower() != "auto":
                return True
    except Exception:
        pass
    return False


def _select_locale():
    # Priority: ?lang= query -> manual ssm_lang cookie -> saved user preference -> auto-detected ssm_lang cookie -> machine language
    if not has_request_context():
        return "en"

    q = (request.args.get("lang") or "").strip()
    if q:
        c0 = _canon(q)
        if c0 == "auto":
            g._forced_lang = "auto"
            g._forced_lang_manual = False
            return _machine_locale()
        c = _safe_locale(c0)
        g._forced_lang = c
        g._forced_lang_manual = True
        return c

    if request.cookies.get(_LANG_MANUAL_COOKIE) == "1":
        c_manual = (request.cookies.get(_LANG_COOKIE) or "").strip()
        if c_manual:
            c0 = _canon(c_manual)
            if c0 != "auto":
                return _safe_locale(c0)

    try:
        if (not _is_cloud_mode()) or (_current_user() is not None):
            s = _load_settings()
            pref = (s.get("preferred_locale") or "auto").strip()
            if pref and pref.lower() != "auto":
                return _safe_locale(_canon(pref))
    except Exception:
        pass

    c_auto = (request.cookies.get(_LANG_COOKIE) or "").strip()
    if c_auto:
        c0 = _canon(c_auto)
        if c0 != "auto":
            return _safe_locale(c0)

    return _machine_locale()


babel.init_app(app, locale_selector=_select_locale, default_locale="en")


def _t(msgid: str) -> str:
    try:
        loc = str(get_locale() or "en")
    except Exception:
        loc = _select_locale()
    return lang_t(msgid, loc)


@app.after_request
def _content_language(resp):
    with contextlib.suppress(Exception):
        loc = str(get_locale() or _select_locale() or "en").replace("_", "-")
        resp.headers["Content-Language"] = loc
        resp.vary.add("Accept-Language")
        resp.vary.add("Cookie")
        if getattr(g, "_forced_lang", None) is not None:
            if g._forced_lang == "auto":
                resp.delete_cookie(_LANG_COOKIE, path="/")
                resp.delete_cookie(_LANG_MANUAL_COOKIE, path="/")
            else:
                resp.set_cookie(_LANG_COOKIE, g._forced_lang, max_age=60 * 60 * 24 * 365, samesite="Lax", path="/")
                if getattr(g, "_forced_lang_manual", False):
                    resp.set_cookie(_LANG_MANUAL_COOKIE, "1", max_age=60 * 60 * 24 * 365, samesite="Lax", path="/")
    return resp


@app.get("/i18n/set")
def i18n_set():
    lang = (request.args.get("lang") or "").strip()
    is_auto = (request.args.get("auto") or "").strip().lower() in ("1", "true", "yes")
    ref = _safe_next_url(request.args.get("next"))
    resp = redirect(ref)
    resp.delete_cookie("lang", path="/")
    if lang:
        c = _canon(lang)
        if c == "auto":
            resp.delete_cookie(_LANG_COOKIE, path="/")
            resp.delete_cookie(_LANG_MANUAL_COOKIE, path="/")
        else:
            resp.set_cookie(_LANG_COOKIE, c, max_age=60 * 60 * 24 * 365, samesite="Lax", path="/")
            if is_auto:
                resp.delete_cookie(_LANG_MANUAL_COOKIE, path="/")
            else:
                resp.set_cookie(_LANG_MANUAL_COOKIE, "1", max_age=60 * 60 * 24 * 365, samesite="Lax", path="/")
                # Keep logged-in user's saved preference synced when changed manually
                with contextlib.suppress(Exception):
                    if (not _is_cloud_mode()) or (_current_user() is not None):
                        s = _load_settings()
                        s["preferred_locale"] = c
                        _save_settings(s)
    return resp


# --------------------------------------------------------------------------------------
# Template filters / inject
# --------------------------------------------------------------------------------------
@app.template_filter("dt")
def jinja_dt(d, style="short"):
    try:
        if isinstance(d, str):
            d = datetime.fromisoformat(d)
    except Exception:
        pass
    if not isinstance(d, datetime):
        return d
    loc = str(get_locale() or "en")
    try:
        fmt = "short" if style == "short" else ("medium" if style == "medium" else "long")
        return format_datetime(d, format=fmt, locale=loc)
    except Exception:
        return d.strftime("%d/%m/%Y %H:%M")


@app.template_filter("money")
def jinja_money(v):
    try:
        n = float(v)
    except Exception:
        n = 0.0
    if n != n:  # NaN guard
        n = 0.0
    loc = str(get_locale() or "en")
    try:
        return format_decimal(n, format="#,##0.00", locale=loc)
    except Exception:
        return f"{n:,.2f}"


# --------------------------------------------------------------------------------------
# PDF helpers (fpdf2 core fonts are Latin-1; sanitize to avoid UnicodeEncodeError)
# --------------------------------------------------------------------------------------
_PDF_PUNCT_MAP = {
    "\u00A0": " ",   # NBSP
    "\u2013": "-",   # en dash
    "\u2014": "-",   # em dash
    "\u2212": "-",   # minus
    "\u2018": "'", "\u2019": "'", "\u201B": "'",  # single quotes
    "\u201C": '"', "\u201D": '"', "\u201F": '"',  # double quotes
    "\u2026": "...", # ellipsis
}

def _sanitize_text_pdf(txt) -> str:
    """Sanitize text for FPDF core fonts (keeps Latin-1; replaces unsupported chars)."""
    if txt is None:
        return ""
    s = str(txt)
    # normalize newlines
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    # replace common punctuation with safe ASCII
    for k, v in _PDF_PUNCT_MAP.items():
        s = s.replace(k.encode("utf-8").decode("unicode_escape"), v)
    # drop other control chars (except \n and \t -> space)
    s = "".join((" " if ch == "\t" else ch) for ch in s if (ch == "\n" or ord(ch) >= 32))
    # keep latin-1, replace anything else
    try:
        return s.encode("latin-1", "replace").decode("latin-1")
    except Exception:
        # last resort: strip accents to ASCII
        try:
            nk = unicodedata.normalize("NFKD", s)
            nk = "".join(ch for ch in nk if not unicodedata.combining(ch))
            return nk.encode("ascii", "ignore").decode("ascii")
        except Exception:
            return s

@app.context_processor
def inject():
    def current_lang_tag():
        try:
            loc = str(get_locale() or 'en')
            # validate
            Locale.parse(loc)
        except Exception:
            loc = _safe_locale(getattr(g, '_forced_lang', None) or _select_locale())
        return loc.replace('_','-')

    def text_dir():
        return "rtl" if is_rtl(current_lang_tag()) else "ltr"

    def current_theme_mode():
        return (_load_settings().get("theme_mode") or "auto").lower()

    cur_user = _current_user()
    can_load_user_data = (not _is_cloud_mode()) or (cur_user is not None)
    return dict(
        _=_t,
        current_lang_tag=current_lang_tag,
        text_dir=text_dir,
        current_theme_mode=current_theme_mode,
        DEFAULT_DATA_DIR=_posix(_default_appdata_ssm_data_dir()),
        BUSINESS=_load_business() if can_load_user_data else {},
        SETTINGS=_load_settings() if can_load_user_data else dict(_DEFAULT_SETTINGS),
        THEME_CHOICES=[("light", _t("Light")), ("dark", _t("Dark")), ("auto", _t("Auto"))],
        LANGUAGE_CHOICES=SUPPORTED_LOCALES,
        MACHINE_LOCALE=_machine_locale(),
        USER_HAS_MANUAL_LANG=_user_has_manual_lang(),
        CURRENT_USER=cur_user,
        IS_ADMIN=_is_admin_user(cur_user),
        ROOT_ADMIN_EMAIL=_pg.ROOT_ADMIN_EMAIL,
        IS_CLOUD_MODE=_is_cloud_mode(),
        CLOUD_DB_READY=_use_postgres(),
        EMAIL_CONFIGURED=_mailer.is_email_configured(),
    )


# --------------------------------------------------------------------------------------
# JSON helpers
# --------------------------------------------------------------------------------------
def _load_json(p: Path, default):
    try:
        return json.loads(p.read_text("utf-8")) if p.exists() else default
    except Exception:
        return default


def _save_json(p: Path, obj):
    try:
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(p)
        return True
    except Exception as e:
        print("[JSON] write fail:", e)
        return False


# --------------------------------------------------------------------------------------
# Export/Import bundle (SSM signed format) â€” "recognizable only by the program"
# --------------------------------------------------------------------------------------
_EXPORT_KEY_FILE = CONFIG_DIR / "export_key.json"

def _get_export_key() -> bytes:
    """
    Key persisted on disk (CONFIG_DIR) or derived from SECRET_KEY in cloud mode
    so exported bundles remain verifiable across serverless instances.
    """
    if _SECRET_KEY_ENV:
        return hashlib.sha256(f"ssm-export-v1:{_SECRET_KEY_ENV}".encode("utf-8")).digest()
    try:
        if _EXPORT_KEY_FILE.exists():
            raw = json.loads(_EXPORT_KEY_FILE.read_text("utf-8"))
            k = raw.get("key_b64") if isinstance(raw, dict) else None
            if isinstance(k, str) and k.strip():
                return base64.b64decode(k.encode("ascii"))
    except Exception:
        pass

    key = secrets.token_bytes(32)
    try:
        payload = {"key_b64": base64.b64encode(key).decode("ascii")}
        _EXPORT_KEY_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    except Exception:
        pass
    return key


def _kid_from_key(key: bytes) -> str:
    try:
        return hashlib.sha256(key).hexdigest()[:10]
    except Exception:
        return "default"


def _canon_json_bytes(obj) -> bytes:
    s = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return s.encode("utf-8")


def _hmac_b64url(key: bytes, msg: bytes) -> str:
    mac = hmac.new(key, msg, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")


def _sign_bundle_payload(payload: dict) -> dict:
    key = _get_export_key()
    kid = _kid_from_key(key)
    mac = _hmac_b64url(key, _canon_json_bytes(payload))
    return {"alg": "HS256", "kid": kid, "mac": mac}


def _verify_bundle(bundle: dict) -> tuple[bool, str]:
    if not isinstance(bundle, dict):
        return (False, "invalid_json")

    if bundle.get("format") != "SSM_DATA_V1" or bundle.get("ssm_bundle") is not True:
        return (False, "invalid_format")

    sig = bundle.get("sig")
    if not isinstance(sig, dict):
        return (False, "missing_sig")

    got_mac = str(sig.get("mac") or "")
    got_kid = str(sig.get("kid") or "")
    if not got_mac or not got_kid:
        return (False, "bad_sig")

    payload = dict(bundle)
    payload.pop("sig", None)

    key = _get_export_key()
    if _kid_from_key(key) != got_kid:
        return (False, "wrong_key")

    exp = _hmac_b64url(key, _canon_json_bytes(payload))
    if not hmac.compare_digest(exp, got_mac):
        return (False, "bad_mac")

    return (True, "ok")


# --------------------------------------------------------------------------------------
# Business
# --------------------------------------------------------------------------------------
def _load_business() -> dict:
    if _use_postgres():
        uid = _current_user_id()
        if uid is None:
            return {}
        try:
            return _pg.load_business(uid)
        except Exception as e:
            print("[BUSINESS] pg load fail:", e)
            return {}
    raw = _load_json(BUSINESS_FILE, {})
    return raw if isinstance(raw, dict) else {}


def _save_business(data: dict) -> None:
    if _use_postgres():
        uid = _current_user_id()
        if uid is None:
            return
        try:
            _pg.save_business(uid, data or {})
        except Exception as e:
            print("[BUSINESS] pg write fail:", e)
        return
    _save_json(BUSINESS_FILE, data or {})


_IMG_DATAURL_RE = re.compile(
    r'^data:image/(png|jpe?g|webp|gif|bmp|svg\+xml);base64,[A-Za-z0-9+/=\s]+$',
    re.IGNORECASE
)

def _dataurl_to_image_bytes(dataurl: str) -> tuple[bytes | None, str | None]:
    """Decode a data:image/...;base64,... into bytes and return (bytes, ext).

    We convert WEBP/GIF/BMP to PNG when Pillow is available, because some fpdf2 builds
    don't support these formats directly.
    """
    try:
        s = (dataurl or "").strip()
        if not s.startswith("data:image/") or ";base64," not in s:
            return None, None
        head, b64 = s.split(";base64,", 1)
        mime = head[len("data:"):]  # image/png
        ext = mime.split("/", 1)[1].lower()
        raw = base64.b64decode(b64.encode("utf-8"), validate=False)

        if ext in ("png", "jpg", "jpeg"):
            return raw, ext

        # Convert to PNG if possible
        try:
            from PIL import Image  # type: ignore
            import io as _io
            im = Image.open(_io.BytesIO(raw))
            out = _io.BytesIO()
            im.save(out, format="PNG")
            return out.getvalue(), "png"
        except Exception:
            return raw, ext
    except Exception:
        return None, None



# --------------------------------------------------------------------------------------
# Clients DB (persistente)
# --------------------------------------------------------------------------------------
def _load_clients_db() -> list[dict]:
    if _use_postgres():
        uid = _current_user_id()
        if uid is None:
            return []
        try:
            raw = _pg.load_clients(uid)
        except Exception as e:
            print("[CLIENTS] pg load fail:", e)
            raw = []
    else:
        raw = _load_json(CLIENTS_FILE, [])
    items = raw if isinstance(raw, list) else []
    out = []
    for c in items:
        d = dict(c or {})
        code = str(d.get("code", "") or "").strip()
        if not re.fullmatch(r"\d{6}", code or ""):
            continue
        d.setdefault("name", "")
        d.setdefault("address", "")
        d.setdefault("contact", "")
        d.setdefault("client_description", d.get("description", "") or "")
        d.setdefault("sales_count", int(d.get("sales_count", 0) or 0))

        ca = d.get("created_at")
        if isinstance(ca, datetime):
            d["created_at"] = ca.isoformat()
        elif not isinstance(ca, str):
            d["created_at"] = datetime.now().isoformat()

        out.append(d)

    out.sort(key=lambda x: (x.get("created_at") or ""), reverse=True)
    return out


def _save_clients_db(items: list[dict]) -> bool:
    if _use_postgres():
        uid = _current_user_id()
        if uid is None:
            return False
        try:
            return _pg.save_clients(uid, items)
        except Exception as e:
            print("[CLIENTS] pg write fail:", e)
            return False
    return _save_json(CLIENTS_FILE, items)


# --------------------------------------------------------------------------------------
# Sales load/save (CORRIGIDO p/ aceitar formatos antigos e expor amount/final_amount)
# --------------------------------------------------------------------------------------
def _parse_money_any(v) -> float:
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return 0.0
    s = re.sub(r"[^\d,.\-]", "", s)
    if not s:
        return 0.0

    # 1.234,56 / 1,234.56
    if "," in s and "." in s:
        lc = s.rfind(",")
        ld = s.rfind(".")
        dec = "," if lc > ld else "."
        grp = "." if dec == "," else ","
        s = s.replace(grp, "").replace(dec, ".")
        try:
            return float(s)
        except Exception:
            return 0.0

    # 1.234 (pt) ou 1,234 (en) -> tenta inferir
    if "," in s:
        # se parece "1,234" e nÃ£o tem decimais -> remove vÃ­rgula como grupo
        if re.fullmatch(r"-?\d{1,3}(,\d{3})+", s):
            s = s.replace(",", "")
        else:
            s = s.replace(".", "").replace(",", ".")
    else:
        # sÃ³ ponto
        if re.fullmatch(r"-?\d{1,3}(\.\d{3})+", s):
            s = s.replace(".", "")
    try:
        return float(s)
    except Exception:
        return 0.0


def _safe_str(v) -> str:
    """Texto enxuto: str() tolerante a None + strip(). Usado nos exports CSV."""
    return (str(v) if v is not None else "").strip()


def _as_dt(v):
    """datetime a partir de datetime ou string ISO ('Z' aceito); None se nao der.
    Diferente de _coerce_created_at, que sempre devolve um datetime (fallback now)."""
    if isinstance(v, datetime):
        return v
    if isinstance(v, str) and v.strip():
        try:
            return datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except Exception:
            return None
    return None


def _coerce_created_at(v) -> datetime:
    if isinstance(v, datetime):
        return v
    if isinstance(v, (int, float)) and v > 0:
        try:
            return datetime.fromtimestamp(float(v))
        except Exception:
            return datetime.now()
    if isinstance(v, str) and v.strip():
        s = v.strip()
        # ISO
        try:
            return datetime.fromisoformat(s)
        except Exception:
            pass
        # dd/mm/yyyy hh:mm
        m = re.match(r"^(\d{2})/(\d{2})/(\d{4})(?:\s+(\d{2}):(\d{2})(?::(\d{2}))?)?$", s)
        if m:
            dd, mm, yy = int(m.group(1)), int(m.group(2)), int(m.group(3))
            hh = int(m.group(4) or 0)
            mi = int(m.group(5) or 0)
            ss = int(m.group(6) or 0)
            try:
                return datetime(yy, mm, dd, hh, mi, ss)
            except Exception:
                return datetime.now()
    return datetime.now()


def _normalize_sale_dict(raw: dict) -> dict:
    d = dict(raw or {})

    # aliases (formatos antigos)
    if "amount" not in d and "value" in d:
        d["amount"] = d.get("value")
    if "final_amount" not in d and "final_value" in d:
        d["final_amount"] = d.get("final_value")
    if "sale_description" not in d and "description" in d:
        d["sale_description"] = d.get("description")

    d.setdefault("code", "")
    d.setdefault("name", "")
    d.setdefault("address", "")
    d.setdefault("contact", "")
    d.setdefault("client_description", "")
    d.setdefault("product", "")
    d.setdefault("sale_description", "")

    d["amount"] = _parse_money_any(d.get("amount"))
    if "final_amount" in d and d.get("final_amount") not in (None, ""):
        d["final_amount"] = _parse_money_any(d.get("final_amount"))
    else:
        d["final_amount"] = float(d.get("amount") or 0.0)

    d["created_at"] = _coerce_created_at(d.get("created_at") or d.get("date") or d.get("datetime"))

    # id (garante int)
    try:
        d["id"] = int(d.get("id", 0) or 0)
    except Exception:
        d["id"] = 0

    return d


def _save_sales_raw_items(items: list[dict]) -> bool:
    out = []
    for v in items:
        e = dict(v)
        if isinstance(e.get("created_at"), datetime):
            e["created_at"] = e["created_at"].isoformat()
        out.append(e)
    if _use_postgres():
        uid = _current_user_id()
        if uid is None:
            return False
        try:
            return _pg.save_sales_raw(uid, out)
        except Exception as e:
            print("[SALES] pg write fail:", e)
            return False
    return _save_json(SALES_FILE, out)


def _load_sales() -> tuple[list[dict], int]:
    if _use_postgres():
        uid = _current_user_id()
        if uid is None:
            return [], 1
        try:
            raw = _pg.load_sales_raw(uid)
        except Exception as e:
            print("[SALES] pg load fail:", e)
            raw = []
    else:
        raw = _load_json(SALES_FILE, [])
    data_list: list

    if isinstance(raw, list):
        data_list = raw
    elif isinstance(raw, dict):
        # formatos antigos: {"sales":[...]} / {"items":[...]}
        if isinstance(raw.get("sales"), list):
            data_list = raw["sales"]
        elif isinstance(raw.get("items"), list):
            data_list = raw["items"]
        else:
            data_list = []
    else:
        data_list = []

    sales: list[dict] = []
    used_ids: set[int] = set()
    mx = 0
    changed = False

    for item in data_list:
        if not isinstance(item, dict):
            continue
        d = _normalize_sale_dict(item)

        sid = int(d.get("id", 0) or 0)
        if sid <= 0 or sid in used_ids:
            sid = mx + 1
            d["id"] = sid
            changed = True

        used_ids.add(sid)
        mx = max(mx, sid)

        sales.append(d)

    # ordena (mais recente primeiro por padrÃ£o)
    sales.sort(key=lambda x: x.get("created_at") or datetime.min, reverse=True)

    # se ajustou ids/formato, persiste list normalizada
    if changed:
        _save_sales_raw_items(sales)

    next_id = (mx + 1) if sales else 1
    return sales, next_id


_FALLBACK_SALES: list[dict] = []
_FALLBACK_NEXT_ID: int = 1


def _get_sales_state() -> tuple[list[dict], int]:
    global _FALLBACK_SALES, _FALLBACK_NEXT_ID
    if has_request_context():
        st = getattr(g, "_ssm_sales_state", None)
        if st is None:
            st = _load_sales()
            g._ssm_sales_state = st
        return st
    _FALLBACK_SALES, _FALLBACK_NEXT_ID = _load_sales()
    return _FALLBACK_SALES, _FALLBACK_NEXT_ID


def _get_sales() -> list[dict]:
    return _get_sales_state()[0]


def _set_sales(sales: list[dict], next_id: int | None = None) -> None:
    global _FALLBACK_SALES, _FALLBACK_NEXT_ID
    if next_id is None:
        mx = max((int(v.get("id", 0) or 0) for v in sales), default=0)
        next_id = mx + 1
    if has_request_context():
        g._ssm_sales_state = (sales, int(next_id))
    else:
        _FALLBACK_SALES, _FALLBACK_NEXT_ID = sales, int(next_id)


def _alloc_sale_id() -> int:
    sales, nid = _get_sales_state()
    _set_sales(sales, nid + 1)
    return nid


def _reload_sales_from_disk():
    global _FALLBACK_SALES, _FALLBACK_NEXT_ID
    st = _load_sales()
    if has_request_context():
        g._ssm_sales_state = st
    else:
        _FALLBACK_SALES, _FALLBACK_NEXT_ID = st


def _save_sales():
    # salva SEM perder campos esperados pelo sales.html
    sales = _get_sales()
    ok = _save_sales_raw_items(sales)
    _sync_clients_db_from_sales()
    return ok


# --------------------------------------------------------------------------------------
# Clients derived from sales (sincroniza sales_count, etc.)
# --------------------------------------------------------------------------------------
def _clients_map_from_sales_latest() -> dict[str, dict]:
    m: dict[str, dict] = {}
    for v in _get_sales():
        code = str(v.get("code", "") or "").strip()
        if not re.fullmatch(r"\d{6}", code or ""):
            continue
        cur = m.get(code)
        if (not cur) or (v.get("created_at") > cur.get("created_at")):
            m[code] = {
                "code": code,
                "name": v.get("name", "") or "",
                "address": v.get("address", "") or "",
                "contact": v.get("contact", "") or "",
                "client_description": v.get("client_description", "") or "",
                "created_at": v.get("created_at"),
            }
    return m


def _sync_clients_db_from_sales():
    db_list = _load_clients_db()
    db = {c["code"]: c for c in db_list}

    cnt = defaultdict(int)
    for s in _get_sales():
        code = str(s.get("code", "") or "").strip()
        if re.fullmatch(r"\d{6}", code or ""):
            cnt[code] += 1

    sales_latest = _clients_map_from_sales_latest()
    for code, info in sales_latest.items():
        if not re.fullmatch(r"\d{6}", code or ""):
            continue

        if code not in db:
            ca = info.get("created_at")
            db[code] = {
                "code": code,
                "name": info.get("name", "") or "",
                "address": info.get("address", "") or "",
                "contact": info.get("contact", "") or "",
                "client_description": info.get("client_description", "") or "",
                "created_at": ca.isoformat() if isinstance(ca, datetime) else datetime.now().isoformat(),
                "sales_count": 0,
            }
        else:
            if info.get("name"):
                db[code]["name"] = info["name"]
            if info.get("address"):
                db[code]["address"] = info["address"]
            if info.get("contact"):
                db[code]["contact"] = info["contact"]
            if info.get("client_description") is not None:
                db[code]["client_description"] = info.get("client_description", "") or db[code].get("client_description", "")

    for code, c in db.items():
        c["sales_count"] = int(cnt.get(code, 0))

    out = list(db.values())
    out.sort(key=lambda x: (x.get("created_at") or ""), reverse=True)
    _save_clients_db(out)


def clients_map_latest() -> dict[str, dict]:
    db = {c["code"]: c for c in _load_clients_db()}
    sales_latest = _clients_map_from_sales_latest()

    for code, info in sales_latest.items():
        if not re.fullmatch(r"\d{6}", code or ""):
            continue
        if code in db:
            db[code]["name"] = info.get("name", "") or db[code].get("name", "")
            db[code]["address"] = info.get("address", "") or db[code].get("address", "")
            db[code]["contact"] = info.get("contact", "") or db[code].get("contact", "")
            db[code]["client_description"] = info.get("client_description", "") or db[code].get("client_description", "")

            dt_sales = info.get("created_at")
            dt_db = None
            try:
                dt_db = datetime.fromisoformat(db[code].get("created_at")) if isinstance(db[code].get("created_at"), str) else None
            except Exception:
                dt_db = None
            newest = max([d for d in [dt_sales, dt_db] if isinstance(d, datetime)], default=dt_sales or dt_db)
            if isinstance(newest, datetime):
                db[code]["created_at"] = newest.isoformat()
        else:
            ca = info.get("created_at")
            db[code] = {
                "code": code,
                "name": info.get("name", "") or "",
                "address": info.get("address", "") or "",
                "contact": info.get("contact", "") or "",
                "client_description": info.get("client_description", "") or "",
                "created_at": ca.isoformat() if isinstance(ca, datetime) else datetime.now().isoformat(),
                "sales_count": 0
            }

    return db


def generate_unique_code() -> str:
    existing = set(clients_map_latest().keys())
    for _ in range(2000):
        c = f"{random.randint(0, 999999):06d}"
        if c not in existing:
            return c
    raise RuntimeError("unique code fail")


def update_client_everywhere(code, name, addr, cont, desc):
    for v in _get_sales():
        if v.get("code") == code:
            v["name"] = name
            v["address"] = addr
            v["contact"] = cont
            v["client_description"] = desc


def available_years(sales_list: list[dict] | None = None) -> list[int]:
    src = sales_list if sales_list is not None else _get_sales()
    ys = sorted({(v.get("created_at") or datetime.now()).year for v in src if isinstance(v.get("created_at"), datetime)})
    return ys or [datetime.now().year]


def _month_pairs():
    loc = str(get_locale() or "en")
    try:
        names = get_month_names("wide", locale=loc)
        return [(i, names[i].capitalize()) for i in range(1, 13)]
    except Exception:
        base = ["January", "February", "March", "April", "May", "June",
                "July", "August", "September", "October", "November", "December"]
        return [(i, _t(n)) for i, n in enumerate(base, 1)]


# --------------------------------------------------------------------------------------
# Filters (sales/clients)
# --------------------------------------------------------------------------------------
def _load_filters():
    default = {
        "sales": {"q": "", "field": "code", "order": "desc", "month": None, "year": None},
        "clients": {"q": "", "field": "code", "order": "desc", "month": None, "year": None},
        "combined": {"q": "", "field": "all", "order": "desc", "month": None, "year": None},
    }
    if _use_postgres():
        uid = _current_user_id()
        if uid is None:
            raw = default
        else:
            try:
                raw = _pg.load_filters(uid)
            except Exception as e:
                print("[FILTERS] pg load fail:", e)
                raw = default
    else:
        raw = _load_json(FILTERS_FILE, default)
    if not isinstance(raw, dict):
        raw = default
    for sec in ("sales", "clients", "combined"):
        raw.setdefault(sec, default[sec].copy())
        for k in default[sec]:
            raw[sec].setdefault(k, default[sec][k])
    return raw


def _save_filters(f):
    if _use_postgres():
        uid = _current_user_id()
        if uid is None:
            return
        try:
            _pg.save_filters(uid, f)
        except Exception as e:
            print("[FILTERS] pg write fail:", e)
        return
    _save_json(FILTERS_FILE, f)


def _apply_sales_filters(sales: list[dict], sf: dict) -> list[dict]:
    order = (sf.get("order") or "desc").lower()
    month = sf.get("month", None)
    year = sf.get("year", None)
    q = (sf.get("q") or "").strip()
    field = (sf.get("field") or "code").lower()

    data = []
    for v in sales:
        dt = v.get("created_at")
        if not isinstance(dt, datetime):
            continue
        if month is not None and dt.month != month:
            continue
        if year is not None and dt.year != year:
            continue
        data.append(v)

    if q:
        qn = q.lower()

        def match(v):
            if field == "code":
                return qn in (str(v.get("code", "")) or "").lower()
            if field == "product":
                return qn in (str(v.get("product", "")) or "").lower()
            if field == "description":
                return qn in (str(v.get("sale_description", "")) or "").lower()
            return True

        data = [v for v in data if match(v)]

    data.sort(key=lambda v: v.get("created_at") or datetime.min, reverse=(order != "asc"))
    return data


def _get_param_int(n):
    if n not in request.args:
        return None, False
    raw = (request.args.get(n, "") or "").strip()
    if raw == "":
        return None, True
    try:
        return int(raw), True
    except Exception:
        return None, True


def _get_param_str(n):
    if n not in request.args:
        return None, False
    return request.args.get(n), True


# --------------------------------------------------------------------------------------
# Home / Welcome / First setup
# --------------------------------------------------------------------------------------
@app.get("/home", endpoint="landing_page")
def landing_page():
    return render_template("landing.html", is_logged_in=(_current_user() is not None))


@app.route("/")
def home():
    if _is_cloud_mode() and _current_user() is None:
        return render_template("landing.html", is_logged_in=False)

    s = _load_settings()

    if bool(s.get("setup_done")):
        return redirect(url_for("list_combined"))

    d = _load_business()
    has_any = any((d.get(k) or "").strip() for k in (
        "name", "phone", "addr1", "tax_id", "logo_dataurl"
    ))
    if has_any:
        s["setup_done"] = True
        _save_settings(s)
        with contextlib.suppress(Exception):
            _save_bootstrap_dir(Path(s.get("data_dir") or str(DATA_DIR)))
        return redirect(url_for("list_combined"))

    return redirect(url_for("welcome"))


@app.get("/welcome", endpoint="welcome")
def welcome():
    s = _load_settings()
    if bool(s.get("setup_done")):
        return redirect(url_for("list_combined"))

    data = _load_business()
    default_dir = (s.get("explorer_dir") or s.get("pdf_dir") or _DEFAULT_SETTINGS["explorer_dir"])
    return render_template("welcome.html", BUSINESS=data, DEFAULT_DIR=default_dir, SETTINGS=s)


@app.post("/first_setup/save", endpoint="first_setup_save")
def first_setup_save():
    lang = (request.form.get("lang") or request.form.get("lang_select") or _machine_locale()).strip()
    theme_mode = (request.form.get("theme_mode") or "auto").strip().lower()
    base_dir_in = (request.form.get("default_directory") or request.form.get("dir") or request.form.get("dirInput") or "").strip()

    if theme_mode not in ("light", "dark", "auto"):
        theme_mode = "auto"

    target_dir = DATA_DIR
    try:
        lower = base_dir_in.lower()
    except Exception:
        lower = ""
    if (not _is_cloud_mode()) and base_dir_in and ("browser" not in lower) and ("selected folder" not in lower):
        try:
            target_dir = _migrate_data_dir_to(base_dir_in)
        except Exception as e:
            print("[first_setup] migrate error:", e)
            target_dir = DATA_DIR

    s = _load_settings()
    explorer_dir = base_dir_in or s.get("explorer_dir") or _DEFAULT_SETTINGS["explorer_dir"]
    pdf_dir = base_dir_in or s.get("pdf_dir") or explorer_dir or _DEFAULT_SETTINGS["pdf_dir"]

    s.update({
        "preferred_locale": _canon(lang) if lang else _machine_locale(),
        "theme_mode": theme_mode,
        "data_dir": _posix(target_dir),
        "explorer_dir": _posix(explorer_dir),
        "pdf_dir": _posix(pdf_dir),
        "setup_done": True,
    })
    _save_settings(s)
    with contextlib.suppress(Exception):
        _save_bootstrap_dir(Path(s.get("data_dir") or str(DATA_DIR)))

    data = _load_business()
    data.update({
        "name": (request.form.get("name") or "").strip(),
        "phone": (request.form.get("phone") or "").strip(),
        "addr1": (request.form.get("addr1") or "").strip(),
        "tax_id": (request.form.get("tax_id") or "").strip(),
    })

    remove_logo = (request.form.get("remove_logo") or "").lower() in ("on", "1", "true", "yes")
    posted_logo = (request.form.get("logo_dataurl") or "").strip()
    if remove_logo:
        data["logo_dataurl"] = ""
    elif posted_logo and _IMG_DATAURL_RE.match(posted_logo):
        data["logo_dataurl"] = posted_logo

    _save_business(data)

    _reload_sales_from_disk()

    resp = redirect(url_for("list_combined"))
    chosen_lang = _canon(lang) if lang else _machine_locale()
    resp.set_cookie(_LANG_COOKIE, chosen_lang, max_age=60 * 60 * 24 * 365, samesite="Lax", path="/")
    resp.set_cookie(_LANG_MANUAL_COOKIE, "1", max_age=60 * 60 * 24 * 365, samesite="Lax", path="/")
    return resp


# --------------------------------------------------------------------------------------
# Settings / Business
# --------------------------------------------------------------------------------------
@app.get("/settings", endpoint="settings_page")
def settings_page():
    settings = _load_settings()
    language_choices = [("auto", _t("Auto"))] + list(SUPPORTED_LOCALES)
    theme_choices = [("light", _t("Light")), ("dark", _t("Dark")), ("auto", _t("Auto"))]
    return render_template(
        "settings.html",
        active="settings",
        SETTINGS=settings,
        LANGUAGE_CHOICES=language_choices,
        THEME_CHOICES=theme_choices
    )


@app.post("/settings/save", endpoint="save_settings")
def save_settings():
    s = _load_settings()

    has_pref_locale = "preferred_locale" in request.form and bool((request.form.get("preferred_locale") or "").strip())
    pref_locale = (request.form.get("preferred_locale") or s["preferred_locale"]).strip()
    theme_mode = (request.form.get("theme_mode") or s["theme_mode"]).strip().lower()
    data_dir_in = (request.form.get("data_dir") or s["data_dir"]).strip()
    data_dir_in = _expand_appdata_placeholder(data_dir_in)
    explorer_in = (request.form.get("explorer_dir") or s["explorer_dir"]).strip()
    pdf_dir_in = (request.form.get("pdf_dir") or s.get("pdf_dir") or s.get("explorer_dir") or _DEFAULT_SETTINGS["pdf_dir"]).strip()

    if theme_mode not in ("light", "dark", "auto"):
        theme_mode = "auto"
    if not pref_locale:
        pref_locale = "auto"

    old_data_dir = DATA_DIR
    if _is_cloud_mode():
        target_dir = DATA_DIR
    else:
        try:
            base_choice = Path(os.path.expanduser(data_dir_in)).resolve()
            target_dir = _migrate_data_dir_to(base_choice)
        except Exception as e:
            print("[settings/save] migrate error:", e)
            target_dir = DATA_DIR

    # Keep user-selected directories.
    if not explorer_in:
        explorer_in = (s.get("explorer_dir") or _DEFAULT_SETTINGS["explorer_dir"]).strip()
    if not pdf_dir_in:
        pdf_dir_in = (s.get("pdf_dir") or explorer_in or _DEFAULT_SETTINGS["pdf_dir"]).strip()

    s.update({
        "preferred_locale": _canon(pref_locale) if has_pref_locale else s.get("preferred_locale", "auto"),
        "theme_mode": theme_mode,
        "data_dir": _posix(target_dir),
        "explorer_dir": _posix(explorer_in),
        "pdf_dir": _posix(pdf_dir_in),
    })
    _save_settings(s)
    with contextlib.suppress(Exception):
        _save_bootstrap_dir(Path(s.get("data_dir") or str(DATA_DIR)))

    _reload_sales_from_disk()

    resp = redirect(url_for("settings_page"))
    if has_pref_locale:
        c_pref = _canon(pref_locale)
        resp.delete_cookie("lang", path="/")
        if c_pref == "auto":
            resp.delete_cookie(_LANG_COOKIE, path="/")
            resp.delete_cookie(_LANG_MANUAL_COOKIE, path="/")
        else:
            resp.set_cookie(_LANG_COOKIE, c_pref, max_age=60 * 60 * 24 * 365, samesite="Lax", path="/")
            resp.set_cookie(_LANG_MANUAL_COOKIE, "1", max_age=60 * 60 * 24 * 365, samesite="Lax", path="/")
    return resp


# --------------------------------------------------------------------------------------
# Data export/import/reset (used by settings.html)
# --------------------------------------------------------------------------------------
@app.get("/data/export")
def data_export():
    """
    Exporta clientes + vendas no formato legado (data.json) usado pelo Settings.html.
    Esse formato Ã© um bundle assinado (SSM_DATA_V1) para manter compatibilidade.
    """
    try:
        _bin_gc()

        # Carrega do disco (para nÃ£o depender do estado em memÃ³ria)
        clients = _load_clients_db()
        sales, _next_id = _load_sales()
        business = _load_business()

        # Serializa created_at (datetime -> ISO)
        sales_out = []
        for s in sales:
            d = dict(s or {})
            ca = d.get("created_at")
            if isinstance(ca, datetime):
                d["created_at"] = ca.isoformat()
            elif not isinstance(ca, str):
                d["created_at"] = datetime.now().isoformat()
            sales_out.append(d)

        payload = {
            "ssm_bundle": True,
            "format": "SSM_DATA_V1",
            "created_at": datetime.now().isoformat(),
            "data": {
                "clients": clients,
                "sales": sales_out,
                "business": business,
            },
            "meta": {
                "clients_count": int(len(clients)),
                "sales_count": int(len(sales_out)),
            },
        }
        # Assina SEM incluir "sig" no payload assinado
        payload["sig"] = _sign_bundle_payload(dict(payload))

        b = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        fname = "data.json"
        token = _bin_put(b, fname, "application/json", ttl=600)

        return jsonify({
            "ok": True,
            "filename": fname,
            "download_url": url_for("download_token", token=token, _external=True)
        })
    except Exception as e:
        app.logger.exception("data_export failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/data/import")
def data_import():
    """
    Importa clientes + vendas.
    Aceita:
      - Bundle legado assinado: {"ssm_bundle":true,"format":"SSM_DATA_V1","data":{"clients":[...],"sales":[...]},...}
      - Formato simples antigo: {"clients":[...],"sales":[...], ...}
      - Wrapper sem assinatura: {"data":{"clients":[...],"sales":[...]}}
    """
    try:
        up = request.files.get("file")
        if not up:
            return jsonify({"ok": False, "error": _t("No file")}), 400

        raw = up.read()
        try:
            data = json.loads(raw.decode("utf-8", errors="ignore"))
        except Exception:
            return jsonify({"ok": False, "error": _t("Invalid JSON")}), 400

        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": _t("Invalid JSON")}), 400

        verified = None
        verify_reason = None

        clients = None
        sales = None
        business = None

        # 1) Bundle SSM_DATA_V1
        if data.get("ssm_bundle") is True and data.get("format") == "SSM_DATA_V1" and isinstance(data.get("data"), dict):
            ok, reason = _verify_bundle(data)
            verified = bool(ok)
            verify_reason = str(reason)
            inner = data.get("data") or {}
            clients = inner.get("clients")
            sales = inner.get("sales")
            if isinstance(inner.get("business"), dict):
                business = inner.get("business")

        # 2) Formato simples / wrapper sem assinatura
        if not isinstance(clients, list) or not isinstance(sales, list):
            clients = data.get("clients")
            sales = data.get("sales")

        if (not isinstance(clients, list) or not isinstance(sales, list)) and isinstance(data.get("data"), dict):
            inner = data.get("data") or {}
            if isinstance(inner.get("clients"), list) and isinstance(inner.get("sales"), list):
                clients = inner.get("clients")
                sales = inner.get("sales")

        # alguns dumps antigos salvavam sales como [list, next_id]
        if isinstance(sales, (list, tuple)) and len(sales) == 2 and isinstance(sales[0], list) and isinstance(sales[1], int):
            sales = sales[0]

        if not isinstance(clients, list) or not isinstance(sales, list):
            return jsonify({"ok": False, "error": _t("Missing clients/sales")}), 400

        # --- normalizaÃ§Ã£o leve (mantÃ©m compatibilidade com versÃµes antigas) ---
        clients_out = []
        for c in clients:
            if not isinstance(c, dict):
                continue
            d = dict(c or {})
            code = str(d.get("code", "") or "").strip()
            if not re.fullmatch(r"\d{6}", code or ""):
                continue
            d["code"] = code

            # chaves antigas
            if "description" in d and "client_description" not in d:
                d["client_description"] = d.get("description", "") or ""

            d.setdefault("name", "")
            d.setdefault("address", "")
            d.setdefault("contact", "")
            d.setdefault("client_description", "")
            d["sales_count"] = int(d.get("sales_count", 0) or 0)

            ca = d.get("created_at")
            if isinstance(ca, datetime):
                d["created_at"] = ca.isoformat()
            elif not isinstance(ca, str):
                d["created_at"] = datetime.now().isoformat()

            clients_out.append(d)

        sales_out = []
        for s in sales:
            if not isinstance(s, dict):
                continue
            d = dict(s or {})

            # chaves antigas
            if "description" in d and "sale_description" not in d:
                d["sale_description"] = d.get("description", "") or ""
            if "final" in d and "final_amount" not in d:
                d["final_amount"] = d.get("final")
            if "value" in d and "amount" not in d:
                d["amount"] = d.get("value")

            ca = d.get("created_at")
            if isinstance(ca, datetime):
                d["created_at"] = ca.isoformat()
            elif isinstance(ca, (int, float)):
                d["created_at"] = datetime.fromtimestamp(float(ca)).isoformat()
            elif not isinstance(ca, str):
                d["created_at"] = datetime.now().isoformat()

            sales_out.append(d)

        # salva (formato normalizado do app — Postgres na nuvem ou JSON local)
        _save_clients_db(clients_out)
        _save_sales_raw_items(sales_out)
        if isinstance(business, dict):
            _save_business(business)

        # recarrega estado em memÃ³ria e sincroniza contagens
        _reload_sales_from_disk()
        _sync_clients_db_from_sales()

        return jsonify({
            "ok": True,
            "added_sales": int(len(sales_out)),
            "added_clients": int(len(clients_out)),
            "imported_business": bool(business),
            "verified": verified,
            "verify_reason": verify_reason,
        })
    except Exception as e:
        app.logger.exception("data_import failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/data/reset")
def data_reset():
    try:
        _save_clients_db([])
        _save_sales_raw_items([])

        with contextlib.suppress(Exception):
            _save_filters({})

        # "Redefinir" precisa voltar pro estado de instalação nova: também
        # zera Business (nome/logo/endereço/contato) — senão o Welcome
        # reaparece mas com os dados antigos da empresa ainda preenchidos.
        with contextlib.suppress(Exception):
            _save_business({})

        # Marca setup como NÃO concluído e volta idioma para detecção da máquina
        with contextlib.suppress(Exception):
            s = _load_settings()
            s["setup_done"] = False
            s["preferred_locale"] = "auto"
            _save_settings(s)

        _reload_sales_from_disk()
        _sync_clients_db_from_sales()

        resp = make_response(jsonify({"ok": True, "redirect": url_for("welcome")}))
        resp.delete_cookie("lang", path="/")
        return resp
    except Exception as e:
        app.logger.exception("data_reset failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.get("/api/settings")
def api_settings():
    return jsonify({"ok": True, "data": _load_settings()})


@app.get("/business")
def business():
    # mantÃ©m as opÃ§Ãµes de anos sempre atualizadas (recarrega do disco)
    _reload_sales_from_disk()

    data = _load_business()
    return render_template(
        "business.html",
        active="business",
        BUSINESS=data,
        MONTHS=_month_pairs(),
        YEARS=available_years(_get_sales())
    )


def _file_to_dataurl(up) -> str:
    if not up or up.filename == "":
        return ""
    raw = up.read()
    mime, _ = mimetypes.guess_type(up.filename)
    mime = mime or "image/png"
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


@app.post("/business/save", endpoint="save_business")
def save_business():
    data = _load_business()
    data.update({
        "name": (request.form.get("name") or "").strip(),
        "phone": (request.form.get("phone") or "").strip(),
        "addr1": (request.form.get("addr1") or "").strip(),
        "tax_id": (request.form.get("tax_id") or "").strip(),
    })

    remove_logo = (request.form.get("remove_logo") or "").lower() in ("on", "1", "true", "yes")
    posted_logo = (request.form.get("logo_dataurl") or "").strip()
    up = request.files.get("logo")

    if remove_logo:
        data["logo_dataurl"] = ""
    elif posted_logo and _IMG_DATAURL_RE.match(posted_logo):
        data["logo_dataurl"] = posted_logo
    elif up and up.filename:
        data["logo_dataurl"] = _file_to_dataurl(up)

    _save_business(data)
    return redirect(url_for("business"))


@app.get("/api/business")
def api_business():
    return jsonify({"ok": True, "data": _load_business()})


# --------------------------------------------------------------------------------------
# Sale form / create
# --------------------------------------------------------------------------------------
@app.get("/sale")
def new_sale():
    code = (request.args.get("code") or "").strip()
    name = address = contact = client_description = ""
    if code and re.fullmatch(r"\d{6}", code):
        info = clients_map_latest().get(code)
        if info:
            name = info.get("name", "")
            address = info.get("address", "")
            contact = info.get("contact", "")
            client_description = info.get("client_description", "")
    return render_template(
        "management.html",
        mode="sale",
        active="sale",
        code=code,
        auto_checked=True,
        name=name,
        address=address,
        contact=contact,
        client_description=client_description
    )


@app.get("/api/clients")
def api_clients_list():
    q = (request.args.get("q") or "").strip()

    def norm(s: str) -> str:
        return (s or "").strip().lower().encode("latin1", "ignore").decode("latin1")

    items = []
    for c in _load_clients_db():
        items.append({
            "code": c.get("code", "") or "",
            "name": c.get("name", "") or "",
            "contact": c.get("contact", "") or "",
            "address": c.get("address", "") or "",
            "client_description": c.get("client_description", "") or "",
            "created_at": c.get("created_at"),
        })

    if q:
        nq = norm(q)

        def match(it):
            blob = " ".join([it.get("name", ""), it.get("contact", ""), it.get("address", ""), it.get("code", "")])
            return nq in norm(blob)

        items = [it for it in items if match(it)]

    # ordena por created_at desc (iso) e name
    items.sort(key=lambda it: (it.get("created_at") or "", (it.get("name") or "").lower()), reverse=True)
    for it in items:
        it.pop("created_at", None)

    return jsonify(items)


@app.post("/api/clients")
def api_clients_create():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    contact = (data.get("contact") or "").strip()
    address = (data.get("address") or "").strip()
    desc = (data.get("client_description") or data.get("description") or data.get("clientDescription") or "").strip()

    if not name:
        return jsonify(ok=False, error=_t("Name is required.")), 400

    code = generate_unique_code()
    rec = {
        "code": code,
        "name": name,
        "contact": contact,
        "address": address,
        "client_description": desc,
        "created_at": datetime.now().isoformat(),
        "sales_count": 0,
    }

    db = _load_clients_db()
    db.append(rec)
    _save_clients_db(db)

    return jsonify(ok=True, client=rec), 201


@app.get("/api/client/<code>", endpoint="api_client")
def api_client(code):
    if not re.fullmatch(r"\d{6}", code or ""):
        return jsonify({
            "exists": False, "invalid": True,
            "message": _t("Code must have exactly 6 digits (e.g., 012345).")
        })
    info = clients_map_latest().get(code)
    if not info:
        return jsonify({"exists": False, "invalid": False})
    return jsonify({"exists": True, "invalid": False, "client": {
        "code": info.get("code", code),
        "name": info.get("name", "") or "",
        "address": info.get("address", "") or "",
        "contact": info.get("contact", "") or "",
        "client_description": info.get("client_description", "") or "",
    }})


@app.post("/sale", endpoint="post_new_sale")
def post_new_sale():
    form = request.form
    code_in = (form.get("client_code") or form.get("code") or "").strip()
    existing_flag = (form.get("existing_client") or "").strip().lower() in ("1", "true", "yes", "on")

    name_in = (form.get("name") or "").strip()
    addr_in = (form.get("address") or "").strip()
    cont_in = (form.get("contact") or "").strip()
    desc_in = (form.get("clientDescription") or "").strip()

    product = (form.get("product") or "").strip()
    value_str = (form.get("value") or "").strip()
    sale_desc = (form.get("saleDescription") or "").strip()
    no_discount = (form.get("no_discount") in ("on", "1", "true", "yes"))
    final_value_str = (form.get("final_value") or "").strip()

    amount = _parse_money_any(value_str)
    if amount < 0:
        flash(_t("Enter a valid numeric amount (e.g., 1,234.56 or 1.234,56)."), "error")
        return redirect(url_for("new_sale", code=code_in or ""))

    if no_discount or not final_value_str:
        final_amount = amount
    else:
        final_amount = _parse_money_any(final_value_str)
        if final_amount < 0:
            flash(_t("Enter a valid final amount (e.g., 1,000.00) or keep 'No Discount'."), "error")
            return redirect(url_for("new_sale", code=code_in or ""))

    if final_amount > amount + 1e-9:
        flash(_t("Final amount cannot be greater than the original amount."), "error")
        return redirect(url_for("new_sale", code=code_in or ""))

    cmap = clients_map_latest()
    if existing_flag and re.fullmatch(r"\d{6}", code_in or ""):
        code_eff = code_in
        info = cmap.get(code_eff, {}) or {}
        name_eff = name_in or (info.get("name") or "")
        addr_eff = addr_in or (info.get("address") or "")
        cont_eff = cont_in or (info.get("contact") or "")
        desc_eff = desc_in or (info.get("client_description") or "")
    else:
        code_eff = generate_unique_code()
        name_eff, addr_eff, cont_eff, desc_eff = name_in, addr_in, cont_in, desc_in

    if not product:
        flash(_t("Fill the product."), "error")
        return redirect(url_for("new_sale", code=code_eff or ""))

    if not name_eff:
        flash(_t("Name is required."), "error")
        return redirect(url_for("new_sale", code=code_eff or ""))

    record = {
        "id": _alloc_sale_id(),
        "code": code_eff,
        "name": name_eff,
        "address": addr_eff,
        "contact": cont_eff,
        "client_description": desc_eff,
        "product": product,
        "amount": float(amount),
        "final_amount": float(final_amount),
        "no_discount": bool(no_discount),
        "sale_description": sale_desc,
        "created_at": datetime.now(),
    }
    _get_sales().append(record)

    update_client_everywhere(code_eff, name_eff, addr_eff, cont_eff, desc_eff)
    _save_sales()

    return redirect(url_for("list_sales"))


# --------------------------------------------------------------------------------------
# SALES list (AGORA IGUAL AO CLIENTS: recarrega do disco em toda requisiÃ§Ã£o)
# --------------------------------------------------------------------------------------
@app.get("/sales")
def list_sales():
    # âœ… MESMO COMPORTAMENTO DO CLIENTS (snapshot sempre atual)
    _reload_sales_from_disk()

    filters = _load_filters()
    sf = filters.get("sales", {})

    field_in, fset = _get_param_str("field")
    order_in, oset = _get_param_str("order")
    month_in, mset = _get_param_int("month")
    year_in, yset = _get_param_int("year")
    q_in, qset = _get_param_str("q")

    if fset:
        v = (field_in or "").lower()
        sf["field"] = v if v in ("code", "product", "description") else "code"
    if oset:
        sf["order"] = "asc" if (order_in or "desc").lower() == "asc" else "desc"
    if mset:
        sf["month"] = month_in
    if yset:
        sf["year"] = year_in
    if qset:
        sf["q"] = (q_in or "").strip()

    filters["sales"] = sf
    _save_filters(filters)

    sales_cur = _get_sales()
    filtered = _apply_sales_filters(sales_cur, sf)

    # >>> IMPORTANTE: NÃƒO renomear campos. O sales.html usa r.amount e r.final_amount.
    view = []
    for r in filtered:
        view.append({
            "id": int(r.get("id", 0) or 0),
            "code": r.get("code", "") or "",
            "name": r.get("name", "") or "",
            "product": r.get("product", "") or "",
            "sale_description": r.get("sale_description", "") or "",
            "amount": float(r.get("amount", 0.0) or 0.0),
            "final_amount": float(r.get("final_amount", r.get("amount", 0.0)) or 0.0),
            "created_at": r.get("created_at") if isinstance(r.get("created_at"), datetime) else _coerce_created_at(r.get("created_at")),
        })

    subtotal_gross = sum(v.get("amount", 0.0) for v in view)
    subtotal_final = sum(v.get("final_amount", v.get("amount", 0.0)) for v in view)

    return render_template(
        "management.html",
        mode="sales",
        active="sales",
        sales=view,
        subtotal_gross=subtotal_gross,
        subtotal_final=subtotal_final,
        order=sf.get("order", "desc"),
        month=sf.get("month"),
        year=sf.get("year"),
        q=sf.get("q", ""),
        field=sf.get("field", "code"),
        MONTHS=_month_pairs(),
        YEARS=available_years(sales_cur),
    )


# --------------------------------------------------------------------------------------
# CLIENTS list (mantido)
# --------------------------------------------------------------------------------------
def _load_clients_snapshot():
    return _load_clients_db()


@app.get("/clients")
def list_clients():
    filters = _load_filters()
    cf = filters.get("clients", {})

    field_in, fset = _get_param_str("field")
    order_in, oset = _get_param_str("order")
    month_in, mset = _get_param_int("month")
    year_in, yset = _get_param_int("year")
    q_in, qset = _get_param_str("q")

    if fset:
        v = (field_in or "").lower()
        cf["field"] = v if v in ("code", "name", "address", "contact", "description") else "code"
    if oset:
        cf["order"] = "asc" if (order_in or "desc").lower() == "asc" else "desc"
    if mset:
        cf["month"] = month_in
    if yset:
        cf["year"] = year_in
    if qset:
        cf["q"] = (q_in or "").strip()

    filters["clients"] = cf
    _save_filters(filters)

    if cf.get("month") is not None or cf.get("year") is not None:
        # (mantÃ©m coerÃªncia: garante vendas atualizadas antes do recorte por perÃ­odo)
        _reload_sales_from_disk()

        sales_period = [
            v for v in _get_sales()
            if (cf.get("month") is None or (v.get("created_at") and v["created_at"].month == cf["month"]))
            and (cf.get("year") is None or (v.get("created_at") and v["created_at"].year == cf["year"]))
        ]
        cmap = {}
        count = defaultdict(int)
        for v in sales_period:
            code = v.get("code", "")
            if not re.fullmatch(r"\d{6}", str(code or "")):
                continue
            count[code] += 1
            cur = cmap.get(code)
            if (not cur) or (v.get("created_at") > cur.get("created_at")):
                cmap[code] = {
                    "code": code,
                    "name": v.get("name", "") or "",
                    "address": v.get("address", "") or "",
                    "contact": v.get("contact", "") or "",
                    "client_description": v.get("client_description", "") or "",
                    "created_at": v.get("created_at"),
                }
        clients = [{**d, "sales_in_period": count[c]} for c, d in cmap.items()]
    else:
        snapshot = _load_clients_snapshot()
        clients = []
        for c in snapshot:
            ca = c.get("created_at")
            try:
                created_at = datetime.fromisoformat(ca) if isinstance(ca, str) else ca
            except Exception:
                created_at = datetime.now()
            clients.append({
                "code": c.get("code", ""),
                "name": c.get("name") or "",
                "address": c.get("address") or "",
                "contact": c.get("contact") or "",
                "client_description": c.get("client_description") or "",
                "created_at": created_at if isinstance(created_at, datetime) else datetime.now(),
                "sales_in_period": int(c.get("sales_count", 0)),
            })

    if cf.get("q"):
        qn = (cf["q"] or "").lower()
        f = (cf.get("field") or "code")

        def match(c):
            if f == "code":
                return qn in (str(c.get("code", "")) or "").lower()
            if f == "name":
                return qn in (str(c.get("name", "")) or "").lower()
            if f == "address":
                return qn in (str(c.get("address", "")) or "").lower()
            if f == "contact":
                return qn in (str(c.get("contact", "")) or "").lower()
            if f == "description":
                return qn in (str(c.get("client_description", "")) or "").lower()
            return True

        clients = [c for c in clients if match(c)]

    clients.sort(key=lambda c: c.get("created_at") or datetime.min, reverse=(cf.get("order", "desc") == "desc"))

    subtotal_clients = len(clients)
    subtotal_sales = sum(int(c.get("sales_in_period", 0) or 0) for c in clients)

    return render_template(
        "management.html",
        mode="clients",
        active="clients",
        clients=clients,
        subtotal_clients=subtotal_clients,
        subtotal_sales=subtotal_sales,
        order=cf.get("order", "desc"),
        month=cf.get("month"),
        year=cf.get("year"),
        MONTHS=_month_pairs(),
        YEARS=available_years(_get_sales()),
        q=cf.get("q", ""),
        field=cf.get("field", "code"),
    )


# --------------------------------------------------------------------------------------
# COMBINED list (Sales + Clients grouped per client as a single card)
# --------------------------------------------------------------------------------------
@app.get("/combined")
def _redirect_legacy_combined():
    qs = request.query_string.decode("utf-8", errors="ignore")
    target = url_for("list_combined")
    if qs:
        target = f"{target}?{qs}"
    return redirect(target, code=301)


@app.get("/all", endpoint="list_combined")
def list_combined():
    _reload_sales_from_disk()

    filters = _load_filters()
    mf = filters.get("combined", {})

    order_in, oset = _get_param_str("order")
    month_in, mset = _get_param_int("month")
    year_in, yset = _get_param_int("year")
    q_in, qset = _get_param_str("q")

    if oset:
        mf["order"] = "asc" if (order_in or "desc").lower() == "asc" else "desc"
    if mset:
        mf["month"] = month_in
    if yset:
        mf["year"] = year_in
    if qset:
        mf["q"] = (q_in or "").strip()

    filters["combined"] = mf
    _save_filters(filters)

    sales_cur = _get_sales()
    clients_by_code = {c["code"]: c for c in _load_clients_db()}

    order = (mf.get("order") or "desc").lower()
    month = mf.get("month")
    year = mf.get("year")
    q = (mf.get("q") or "").strip().lower()

    groups: dict[str, dict] = {}
    for r in sales_cur:
        dt = r.get("created_at") if isinstance(r.get("created_at"), datetime) else _coerce_created_at(r.get("created_at"))
        if month is not None and dt.month != month:
            continue
        if year is not None and dt.year != year:
            continue

        sid = int(r.get("id", 0) or 0)
        code = str(r.get("code", "") or "").strip()
        cinfo = clients_by_code.get(code) or {}
        name = (cinfo.get("name") or r.get("name") or "").strip()
        contact = (cinfo.get("contact") or r.get("contact") or "").strip()
        address = (cinfo.get("address") or r.get("address") or "").strip()
        client_desc = (cinfo.get("client_description") or r.get("client_description") or "").strip()
        product = (r.get("product") or "").strip()
        sale_desc = (r.get("sale_description") or "").strip()
        amt = float(r.get("amount", 0.0) or 0.0)
        fin = float(r.get("final_amount", amt) or 0.0)

        gkey = f"c-{code}" if code else (f"n-{name.lower()}" if name else f"s-{sid}")
        grp = groups.get(gkey)
        if grp is None:
            grp = {
                "group_key": gkey,
                "code": code,
                "name": name,
                "contact": contact,
                "address": address,
                "client_description": client_desc,
                "sales_list": [],
                "sale_ids": [],
                "amount": 0.0,
                "final_amount": 0.0,
                "created_at": dt,
            }
            groups[gkey] = grp
        else:
            if not grp["contact"] and contact:
                grp["contact"] = contact
            if not grp["address"] and address:
                grp["address"] = address
            if not grp["client_description"] and client_desc:
                grp["client_description"] = client_desc

        grp["sale_ids"].append(sid)
        grp["amount"] += amt
        grp["final_amount"] += fin
        grp["sales_list"].append({
            "id": sid,
            "product": product,
            "desc": sale_desc,
            "amount": amt,
            "final": fin,
            "dt": dt,
            "created": jinja_dt(dt, "short"),
        })

    grouped_view: list[dict] = []
    for grp in groups.values():
        grp["sales_list"].sort(key=lambda s: s["dt"] or datetime.min, reverse=(order != "asc"))
        grp["created_at"] = grp["sales_list"][0]["dt"] if grp["sales_list"] else datetime.min
        grp["sales_count"] = len(grp["sales_list"])

        # Unique product names for card summary
        prod_seen: list[str] = []
        for s in grp["sales_list"]:
            p = s["product"]
            if p and p not in prod_seen:
                prod_seen.append(p)
        grp["products_summary"] = ", ".join(prod_seen)

        # Build full searchable haystack across client + all grouped sales
        if q:
            parts = [
                grp["code"], grp["name"], grp["contact"], grp["address"], grp["client_description"],
            ]
            for s in grp["sales_list"]:
                parts.append(s["product"])
                parts.append(s["desc"])
            if q not in " ".join(parts).lower():
                continue

        # JSON-ready sales items (drop raw datetime object)
        grp["sales_items"] = [
            {
                "id": s["id"],
                "product": s["product"],
                "desc": s["desc"],
                "amount": s["amount"],
                "final": s["final"],
                "created": s["created"],
            }
            for s in grp["sales_list"]
        ]
        grouped_view.append(grp)

    grouped_view.sort(key=lambda x: x.get("created_at") or datetime.min, reverse=(order != "asc"))

    subtotal_clients = len(grouped_view)
    subtotal_sales = sum(v["sales_count"] for v in grouped_view)
    subtotal_gross = sum(v["amount"] for v in grouped_view)
    subtotal_final = sum(v["final_amount"] for v in grouped_view)

    return render_template(
        "management.html",
        mode="combined",
        active="combined",
        sales=grouped_view,
        subtotal_clients=subtotal_clients,
        subtotal_sales=subtotal_sales,
        subtotal_gross=subtotal_gross,
        subtotal_final=subtotal_final,
        order=order,
        month=month,
        year=year,
        q=mf.get("q", ""),
        field="all",
        MONTHS=_month_pairs(),
        YEARS=available_years(sales_cur),
    )


@app.post("/all/delete")
@app.post("/combined/delete")
def combined_bulk_delete():
    """Delete grouped client cards from the Combined ('All') view:
    removes all listed sale IDs, and removes clients that have no remaining sales.
    """
    try:
        payload = request.get_json(silent=True) or {}
        raw_ids = payload.get("ids") or []
        raw_codes = payload.get("codes") or []

        id_set = set()
        for x in raw_ids:
            try:
                id_set.add(int(x))
            except Exception:
                pass

        code_set = {str(c or "").strip() for c in raw_codes if str(c or "").strip()}
        if not id_set and not code_set:
            return jsonify({"ok": False, "error": _t("No selection.")}), 400

        sales_cur = _get_sales()
        before = len(sales_cur)
        sales_new = [v for v in sales_cur if int(v.get("id", 0) or 0) not in id_set]
        deleted_sales = before - len(sales_new)

        _set_sales(sales_new)
        _save_sales()

        # Remove clients whose code was selected and who now have 0 remaining sales
        remaining_codes = {str(v.get("code", "") or "").strip() for v in sales_new if str(v.get("code", "") or "").strip()}
        codes_to_remove = {c for c in code_set if c not in remaining_codes}
        deleted_clients = 0
        if codes_to_remove:
            clients_db = _load_clients_db()
            c_before = len(clients_db)
            clients_new = [c for c in clients_db if str(c.get("code", "") or "").strip() not in codes_to_remove]
            deleted_clients = c_before - len(clients_new)
            _save_clients_db(clients_new)

        return jsonify({"ok": True, "deleted_sales": deleted_sales, "deleted_clients": deleted_clients})
    except Exception as e:
        app.logger.exception("combined_bulk_delete failed")
        return jsonify({"ok": False, "error": str(e)}), 500


# --------------------------------------------------------------------------------------
# Deletes / Updates
# --------------------------------------------------------------------------------------
@app.post("/clients/delete/<code>")
def delete_client(code: str):
    if not re.fullmatch(r"\d{6}", code or ""):
        abort(400)
    sales_cur = _get_sales()
    before = len(sales_cur)
    sales_new = [v for v in sales_cur if v.get("code") != code]
    if len(sales_new) != before:
        _set_sales(sales_new)
        _save_sales()

    # tambÃ©m remove do clients.json (cadastro)
    db = [c for c in _load_clients_db() if c.get("code") != code]
    _save_clients_db(db)

    return ("", 200)



@app.post("/api/clients/delete_sales")
def api_clients_delete_sales():
    """
    Bulk delete (usado pelo clients.html):
    remove todas as vendas associadas aos cÃ³digos informados e remove os clientes do cadastro.
    """
    try:
        payload = request.get_json(silent=True) or {}
        codes = payload.get("codes") or []
        if not isinstance(codes, list):
            return jsonify({"ok": False, "error": "Invalid codes"}), 400

        clean = []
        for c in codes:
            code = str(c or "").strip()
            if re.fullmatch(r"\d{6}", code or ""):
                clean.append(code)

        if not clean:
            return jsonify({"ok": False, "error": "No codes"}), 400

        sset = set(clean)

        # remove vendas
        sales_cur = _get_sales()
        before = len(sales_cur)
        sales_new = [v for v in sales_cur if str(v.get("code", "") or "").strip() not in sset]
        removed_sales = before - len(sales_new)
        if removed_sales:
            _set_sales(sales_new)
            _save_sales()

        # remove do cadastro (clients.json)
        db = _load_clients_db()
        db = [c for c in db if str(c.get("code", "") or "").strip() not in sset]
        _save_clients_db(db)

        return jsonify({"ok": True, "removed_sales": int(removed_sales)})
    except Exception as e:
        app.logger.exception("api_clients_delete_sales failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/sales/delete/<int:sid>")
def delete_sale(sid: int):
    sales_cur = _get_sales()
    for i, v in enumerate(sales_cur):
        if int(v.get("id", 0) or 0) == int(sid):
            sales_cur.pop(i)
            _save_sales()
            return ("", 200)
    return ("", 404)

@app.post("/sales/update/<int:sid>")
def sales_update(sid: int):
    data = request.get_json(silent=True) or {}
    product = (data.get("product") or "").strip()
    desc = (data.get("sale_description") or data.get("description") or "").strip()

    # Accept empty strings (user may want to clear fields)
    amount_raw = data.get("amount")
    final_raw = data.get("final_amount")
    amount = _parse_money_any(amount_raw)
    final_amount = _parse_money_any(final_raw) if final_raw not in (None, "") else amount

    for v in _get_sales():
        if int(v.get("id", 0) or 0) == int(sid):
            v["product"] = product
            v["sale_description"] = desc
            v["amount"] = float(amount)
            v["final_amount"] = float(final_amount)
            ok = _save_sales()
            if not ok:
                return jsonify(ok=False, error=_t("Failed to save.")), 500
            return jsonify(ok=True, sale={
                "id": int(sid),
                "product": v.get("product", ""),
                "sale_description": v.get("sale_description", ""),
                "amount": float(v.get("amount", 0.0) or 0.0),
                "final_amount": float(v.get("final_amount", v.get("amount", 0.0)) or 0.0),
            })
    return jsonify(ok=False, error=_t("Sale not found.")), 404



@app.post("/clients/update/<code>")
def clients_update(code: str):
    code = (code or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return jsonify(ok=False, error=_t("Code must have 6 digits.")), 400

    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    addr = (data.get("address") or "").strip()
    cont = (data.get("contact") or "").strip()
    desc = (data.get("client_description") or data.get("description") or "").strip()

    if not any([name, addr, cont, desc]):
        return jsonify(ok=False, error=_t("Nothing to update.")), 400

    # atualiza no DB de clientes
    db = _load_clients_db()
    found_db = False
    for c in db:
        if c.get("code") == code:
            if name != "":
                c["name"] = name
            if addr != "":
                c["address"] = addr
            if cont != "":
                c["contact"] = cont
            if desc != "":
                c["client_description"] = desc
            found_db = True
            break
    ok_db = True
    if found_db:
        ok_db = _save_clients_db(db)

    # atualiza em todas as vendas
    found = False
    for v in _get_sales():
        if v.get("code") == code:
            if name != "":
                v["name"] = name
            if addr != "":
                v["address"] = addr
            if cont != "":
                v["contact"] = cont
            if desc != "":
                v["client_description"] = desc
            found = True

    if not found and not found_db:
        return jsonify(ok=False, error=_t("Client not found.")), 404

    ok_sales = True
    if found:
        ok_sales = _save_sales()

    if (not ok_db) or (not ok_sales):
        return jsonify(ok=False, error=_t("Failed to save.")), 500

    return jsonify(ok=True, client={
        "code": code,
        "name": name,
        "address": addr,
        "contact": cont,
        "client_description": desc,
    })

def _sanitize_spreadsheet_filename(raw_name: str | None, fallback: str, ext: str = ".csv") -> str:
    ext = ".xlsx" if str(ext or "").lower().lstrip(".") == "xlsx" else ".csv"
    fb_stem = re.sub(r"\.(csv|xlsx)$", "", str(fallback or "spreadsheet"), flags=re.I)
    fb_full = f"{fb_stem}{ext}"
    s = str(raw_name or "").strip()
    if not s:
        return fb_full
    s = re.sub(r"\.(csv|xlsx)$", "", s, flags=re.I).strip()
    # Remove path separators and unsafe filename characters while keeping accents/letters/digits
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", s)
    s = re.sub(r"\s+", "_", s).strip("._ ")
    if not s:
        return fb_full
    return f"{s[:80]}{ext}"


def _sanitize_csv_filename(raw_name: str | None, fallback: str) -> str:
    return _sanitize_spreadsheet_filename(raw_name, fallback, ".csv")


def _build_xlsx_bytes(sheet_title: str, columns: list[dict], rows_data: list[dict], total_label: str) -> bytes:
    """Generate a styled native Excel (.xlsx) workbook with auto-sized columns,
    frozen header row, auto-filter, numeric formats, and real =SUM() total formulas."""
    import io as _io
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    safe_title = re.sub(r'[\[\]:*?/\\]+', ' ', str(sheet_title or 'SSM')).strip()[:31] or 'SSM'
    ws.title = safe_title

    header_font = Font(name="Calibri", size=11, bold=True, color="111827")
    header_fill = PatternFill(start_color="EAF4EE", end_color="EAF4EE", fill_type="solid")
    total_font = Font(name="Calibri", size=11, bold=True, color="111827")
    total_fill = PatternFill(start_color="F3F4F6", end_color="F3F4F6", fill_type="solid")
    body_font = Font(name="Calibri", size=11, color="1F2937")
    accent_bottom = Side(border_style="medium", color="16A34A")
    thin_border = Side(border_style="thin", color="D1D5DB")
    top_total = Side(border_style="thin", color="9CA3AF")

    # Header row
    ws.append([col["label"] for col in columns])
    ws.row_dimensions[1].height = 24
    col_widths = [len(str(col["label"] or "")) for col in columns]

    for c_idx, col in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=c_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.border = Border(bottom=accent_bottom, right=thin_border)
        is_num = col.get("type") in ("money", "int")
        cell.alignment = Alignment(horizontal="right" if is_num else "left", vertical="center")

    # Data rows
    for r_offset, row in enumerate(rows_data, start=2):
        for c_idx, col in enumerate(columns, start=1):
            k = col["key"]
            ctype = col.get("type")
            val = row.get(k, "")
            cell = ws.cell(row=r_offset, column=c_idx)
            cell.font = body_font
            cell.border = Border(bottom=thin_border, right=thin_border)
            if ctype == "money":
                num_v = round(float(val or 0.0), 2)
                cell.value = num_v
                cell.number_format = "#,##0.00"
                cell.alignment = Alignment(horizontal="right", vertical="center")
                col_widths[c_idx - 1] = max(col_widths[c_idx - 1], len(f"{num_v:,.2f}"))
            elif ctype == "int":
                int_v = int(val or 0)
                cell.value = int_v
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right", vertical="center")
                col_widths[c_idx - 1] = max(col_widths[c_idx - 1], len(f"{int_v:,}"))
            else:
                txt = str(val if val is not None else "")
                cell.value = txt
                cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=(len(txt) > 36))
                col_widths[c_idx - 1] = max(col_widths[c_idx - 1], min(len(txt), 42))

    last_data_row = 1 + len(rows_data)
    last_col_letter = get_column_letter(max(1, len(columns)))
    ws.freeze_panes = "A2"
    if rows_data:
        ws.auto_filter.ref = f"A1:{last_col_letter}{last_data_row}"

    # Total footer row with real Excel =SUM() formulas when any numeric column is present
    has_numeric = any(col.get("type") in ("money", "int") for col in columns)
    if rows_data and has_numeric:
        tot_row = last_data_row + 1
        ws.row_dimensions[tot_row].height = 23
        label_placed = False
        for c_idx, col in enumerate(columns, start=1):
            cell = ws.cell(row=tot_row, column=c_idx)
            cell.font = total_font
            cell.fill = total_fill
            cell.border = Border(top=top_total, bottom=accent_bottom, right=thin_border)
            ctype = col.get("type")
            col_letter = get_column_letter(c_idx)
            if ctype == "money":
                cell.value = f"=SUM({col_letter}2:{col_letter}{last_data_row})"
                cell.number_format = "#,##0.00"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif ctype == "int":
                cell.value = f"=SUM({col_letter}2:{col_letter}{last_data_row})"
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif not label_placed:
                cell.value = str(total_label or "Total")
                cell.alignment = Alignment(horizontal="left", vertical="center")
                label_placed = True

    for c_idx, w_len in enumerate(col_widths, start=1):
        col_letter = get_column_letter(c_idx)
        ws.column_dimensions[col_letter].width = max(11, min(w_len + 4, 46))

    bio = _io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


@app.post("/clients/export_csv")
def clients_export_csv():
    """
    Exporta clientes selecionados para XLSX ou CSV (ou devolve dados estruturados quando preview=True).
    """
    try:
        _bin_gc()

        codes: list[str] = []
        data = request.get_json(silent=True)
        is_preview = bool(isinstance(data, dict) and data.get("preview"))
        req_cols = data.get("columns") if isinstance(data, dict) and isinstance(data.get("columns"), list) else None
        req_filename = data.get("filename") if isinstance(data, dict) else None
        req_fmt = str(data.get("format") or "csv").strip().lower() if isinstance(data, dict) else "csv"
        fmt = "xlsx" if req_fmt == "xlsx" else "csv"

        if isinstance(data, dict) and isinstance(data.get("codes"), list):
            for v in data["codes"]:
                s = str(v or "").strip()
                if s:
                    codes.append(s)
        else:
            for v in request.form.getlist("codes") + request.values.getlist("codes"):
                s = str(v or "").strip()
                if s:
                    codes.append(s)

        if not codes:
            for v in request.form.getlist("ids") + request.values.getlist("ids"):
                s = str(v or "").strip()
                if s:
                    codes.append(s)

        codes = list(dict.fromkeys(codes))
        if not codes:
            return jsonify({"ok": False, "error": _t("No selection.")}), 400

        all_clients = _load_clients_db()
        by_code = {str(c.get("code", "")).strip(): c for c in all_clients}

        picked: list[dict] = []
        for code in codes:
            c = by_code.get(str(code).strip())
            if c:
                picked.append(c)

        if not picked:
            return jsonify({"ok": False, "error": _t("No matching clients.")}), 404

        import csv as _csv
        import io as _io

        def _pick_desc(c: dict) -> str:
            for k in ("client_description", "description", "desc", "notes", "note", "obs", "observations"):
                v = c.get(k)
                if v not in (None, ""):
                    return _safe_str(v)
            return ""

        all_columns = [
            {"key": "code", "label": _t("Identification"), "type": "code"},
            {"key": "created_at", "label": _t("Date/Hour"), "type": "datetime"},
            {"key": "name", "label": _t("Name"), "type": "text"},
            {"key": "contact", "label": _t("Contact"), "type": "text"},
            {"key": "address", "label": _t("Address"), "type": "text"},
            {"key": "description", "label": _t("Description"), "type": "text"},
            {"key": "sales_count", "label": _t("Sales"), "type": "int"},
        ]
        if req_cols:
            req_set = {str(k).strip() for k in req_cols}
            active_columns = [col for col in all_columns if col["key"] in req_set]
            if not active_columns:
                active_columns = all_columns
        else:
            active_columns = all_columns

        rows_data: list[dict] = []
        total_sales_count = 0
        for c in picked:
            created = _as_dt(c.get("created_at"))
            sc = int(c.get("sales_count", 0) or 0)
            total_sales_count += sc
            rows_data.append({
                "code": _safe_str(c.get("code", "")),
                "created_at": created.strftime("%Y-%m-%d %H:%M") if created else "",
                "name": _safe_str(c.get("name", "")),
                "contact": _safe_str(c.get("contact", "")),
                "address": _safe_str(c.get("address", "")),
                "description": _pick_desc(c),
                "sales_count": sc,
            })

        stamp = datetime.now().strftime("%Y-%m-%d_%Hh%M")
        _base_name = _t("clients_spreadsheet.csv")
        _stem = _base_name[:-4] if _base_name.lower().endswith(".csv") else _base_name
        default_filename = f"{_stem}_{stamp}.{fmt}"
        filename = _sanitize_spreadsheet_filename(req_filename, default_filename, ext=f".{fmt}")

        if is_preview:
            return jsonify({
                "ok": True,
                "filename": filename,
                "columns": all_columns,
                "rows": rows_data,
                "totals": {
                    "rows": len(rows_data),
                    "sales_count": total_sales_count,
                },
            })

        _saved_path, _opened = (None, False)
        if fmt == "xlsx":
            b = _build_xlsx_bytes(_t("Clients"), active_columns, rows_data, _t("Total"))
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            sio = _io.StringIO()
            w = _csv.writer(sio, lineterminator="\r\n")
            w.writerow([col["label"] for col in active_columns])
            for row in rows_data:
                w.writerow([row[col["key"]] for col in active_columns])
            # UTF-8 com BOM: Excel no Windows so detecta acentuacao corretamente com o BOM.
            b = sio.getvalue().encode("utf-8-sig")
            mime = "text/csv; charset=utf-8"

        token = _bin_put(b, filename, mime, ttl=600)
        return jsonify({
            "ok": True,
            "filename": filename,
            "download_url": url_for("download_token", token=token, _external=True),
            "saved_path": _saved_path,
            "opened": bool(_opened),
        })
    except Exception as e:
        app.logger.exception("clients_export_csv failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/sales/export_csv")
def sales_export_csv():
    """
    Exporta a selecao de vendas para XLSX ou CSV (ou devolve dados estruturados quando preview=True).
    """
    try:
        _bin_gc()

        ids: list[int] = []
        data = request.get_json(silent=True)
        is_preview = bool(isinstance(data, dict) and data.get("preview"))
        req_cols = data.get("columns") if isinstance(data, dict) and isinstance(data.get("columns"), list) else None
        req_filename = data.get("filename") if isinstance(data, dict) else None
        req_fmt = str(data.get("format") or "csv").strip().lower() if isinstance(data, dict) else "csv"
        fmt = "xlsx" if req_fmt == "xlsx" else "csv"

        if isinstance(data, dict) and isinstance(data.get("ids"), list):
            for v in data["ids"]:
                try:
                    ids.append(int(v))
                except Exception:
                    pass
        else:
            for v in request.form.getlist("ids") + request.values.getlist("ids"):
                try:
                    ids.append(int(v))
                except Exception:
                    pass
            vid = request.form.get("id") or request.values.get("id")
            if vid not in (None, ""):
                try:
                    ids.append(int(vid))
                except Exception:
                    pass

        ids = [int(x) for x in ids]
        ids = list(dict.fromkeys(ids))

        if not ids:
            return jsonify({"ok": False, "error": "no_ids"}), 400

        selected = [v for v in _get_sales() if int(v.get("id", 0) or 0) in set(ids)]
        if not selected:
            return jsonify({"ok": False, "error": "not_found"}), 404

        selected.sort(key=lambda r: (r.get("created_at") or datetime.min))

        import csv as _csv
        import io as _io

        all_columns = [
            {"key": "code", "label": _t("Identification"), "type": "code"},
            {"key": "created_at", "label": _t("Date/Hour"), "type": "datetime"},
            {"key": "name", "label": _t("Name"), "type": "text"},
            {"key": "product", "label": _t("Product"), "type": "text"},
            {"key": "description", "label": _t("Description"), "type": "text"},
            {"key": "amount", "label": _t("Value"), "type": "money"},
            {"key": "discount", "label": _t("Discount"), "type": "money"},
            {"key": "final_amount", "label": _t("Final Value"), "type": "money"},
        ]
        if req_cols:
            req_set = {str(k).strip() for k in req_cols}
            active_columns = [col for col in all_columns if col["key"] in req_set]
            if not active_columns:
                active_columns = all_columns
        else:
            active_columns = all_columns

        rows_data: list[dict] = []
        tot_amount = 0.0
        tot_discount = 0.0
        tot_final = 0.0

        for r in selected:
            created = _as_dt(r.get("created_at"))
            code = _safe_str(r.get("code", ""))
            name = _safe_str(r.get("name", ""))
            product = _safe_str(r.get("product", ""))
            desc = _safe_str(r.get("sale_description") or r.get("description") or "")

            try:
                amount = float(r.get("amount", 0) or 0.0)
            except Exception:
                amount = 0.0
            try:
                final_amount = float(r.get("final_amount") if r.get("final_amount") is not None else amount)
            except Exception:
                final_amount = amount

            discount = max(0.0, amount - final_amount)
            tot_amount += amount
            tot_discount += discount
            tot_final += final_amount

            rows_data.append({
                "code": code,
                "created_at": created.strftime("%Y-%m-%d %H:%M") if created else "",
                "name": name,
                "product": product,
                "description": desc,
                "amount": round(amount, 2),
                "discount": round(discount, 2),
                "final_amount": round(final_amount, 2),
            })

        dts = [_as_dt(r.get("created_at")) for r in selected]
        dts = [d for d in dts if isinstance(d, datetime)]
        if dts:
            dmin, dmax = min(dts), max(dts)
            base = f"{dmin.strftime('%Y-%m-%d')}_{dmax.strftime('%Y-%m-%d')}" if dmin.date() != dmax.date() else dmin.strftime("%Y-%m-%d")
        else:
            base = datetime.now().strftime("%Y-%m-%d_%Hh%M")

        _base_name = _t("sales_spreadsheet.csv")
        _stem = _base_name[:-4] if _base_name.lower().endswith(".csv") else _base_name
        default_filename = f"{_stem}_{base}.{fmt}"
        filename = _sanitize_spreadsheet_filename(req_filename, default_filename, ext=f".{fmt}")

        if is_preview:
            return jsonify({
                "ok": True,
                "filename": filename,
                "columns": all_columns,
                "rows": rows_data,
                "totals": {
                    "rows": len(rows_data),
                    "amount": round(tot_amount, 2),
                    "discount": round(tot_discount, 2),
                    "final_amount": round(tot_final, 2),
                },
            })

        _saved_path, _opened = (None, False)
        if fmt == "xlsx":
            out_bytes = _build_xlsx_bytes(_t("Sales"), active_columns, rows_data, _t("Total"))
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            sio = _io.StringIO()
            w = _csv.writer(sio, lineterminator="\r\n")
            w.writerow([col["label"] for col in active_columns])
            for row in rows_data:
                csv_row = []
                for col in active_columns:
                    k = col["key"]
                    if col["type"] == "money":
                        csv_row.append(f"{float(row[k]):.2f}")
                    else:
                        csv_row.append(row[k])
                w.writerow(csv_row)
            # UTF-8 com BOM: Excel no Windows so detecta acentuacao corretamente com o BOM.
            out_bytes = sio.getvalue().encode("utf-8-sig")
            mime = "text/csv; charset=utf-8"

        token = _bin_put(out_bytes, filename, mime, ttl=600)

        return jsonify({
            "ok": True,
            "token": token,
            "filename": filename,
            "download_url": url_for("download_token", token=token, _external=True),
            "saved_path": _saved_path,
            "opened": bool(_opened),
        })
    except Exception as e:
        app.logger.exception("sales_export_csv failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/all/export_csv")
@app.post("/combined/export_csv")
def combined_export_csv():
    try:
        _bin_gc()
        _reload_sales_from_disk()
        payload = request.get_json(silent=True) or {}
        ids_raw = payload.get("ids") or []
        ids = []
        for x in ids_raw:
            try:
                ids.append(int(x))
            except Exception:
                pass
        ids = list(dict.fromkeys(ids))
        if not ids:
            return jsonify({"ok": False, "error": "no_ids"}), 400

        id_set = set(ids)
        selected = [v for v in _get_sales() if int(v.get("id", 0) or 0) in id_set]
        if not selected:
            return jsonify({"ok": False, "error": "not_found"}), 404

        selected.sort(key=lambda r: (r.get("created_at") or datetime.min))
        clients_by_code = {c["code"]: c for c in _load_clients_db()}

        import csv as _csv
        import io as _io

        sio = _io.StringIO()
        w = _csv.writer(sio, lineterminator="\r\n")
        w.writerow([
            _t("Identification"),
            _t("Date/Hour"),
            _t("Name"),
            _t("Contact"),
            _t("Address"),
            _t("Client notes"),
            _t("Product"),
            _t("Description"),
            _t("Value"),
            _t("Discount"),
            _t("Final Value"),
        ])

        for r in selected:
            created = _as_dt(r.get("created_at"))
            code = _safe_str(r.get("code", ""))
            cinfo = clients_by_code.get(code) or {}
            name = _safe_str(cinfo.get("name") or r.get("name") or "")
            contact = _safe_str(cinfo.get("contact") or r.get("contact") or "")
            address = _safe_str(cinfo.get("address") or r.get("address") or "")
            client_desc = _safe_str(cinfo.get("client_description") or r.get("client_description") or "")
            product = _safe_str(r.get("product", ""))
            sale_desc = _safe_str(r.get("sale_description") or r.get("description") or "")

            amount = float(r.get("amount", 0) or 0.0)
            final_amount = float(r.get("final_amount") if r.get("final_amount") is not None else amount)
            discount = max(0.0, amount - final_amount)

            w.writerow([
                code,
                created.strftime("%Y-%m-%d %H:%M") if created else "",
                name,
                contact,
                address,
                client_desc,
                product,
                sale_desc,
                f"{amount:.2f}",
                f"{discount:.2f}",
                f"{final_amount:.2f}",
            ])

        csv_bytes = sio.getvalue().encode("utf-8-sig")
        stamp = datetime.now().strftime("%Y-%m-%d_%Hh%M")
        filename = f"clients_sales_{stamp}.csv"
        token = _bin_put(csv_bytes, filename, "text/csv; charset=utf-8", ttl=600)

        return jsonify({
            "ok": True,
            "token": token,
            "filename": filename,
            "download_url": url_for("download_token", token=token, _external=True),
        })
    except Exception as e:
        app.logger.exception("combined_export_csv failed")
        return jsonify({"ok": False, "error": str(e)}), 500
# --------------------------------------------------------------------
# Receipts (PDF)
# --------------------------------------------------------------------
def _pdf_bytes(pdf: FPDF) -> bytes:
    """
    Compat fpdf/fpdf2:
    - fpdf2 mais novo pode retornar bytes/bytearray em dest="S"
    - fpdf antigo retorna str (latin-1)
    """
    out = pdf.output(dest="S")
    if isinstance(out, (bytes, bytearray)):
        return bytes(out)
    return str(out).encode("latin-1", errors="ignore")


def _slugify_short(s: str, max_len: int = 22) -> str:
    if not s:
        return ""
    t = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode("ascii")
    t = re.sub(r"[^A-Za-z0-9]+", "_", t).strip("_").lower()
    t = re.sub(r"_+", "_", t)
    return t[:max_len].strip("_")


def _find_sale_by_id(sid: str) -> dict | None:
    _reload_sales_from_disk()
    s_sid = str(sid or "").strip()
    if not s_sid:
        return None
    for it in (_get_sales() or []):
        try:
            if str(it.get("code", "")).strip() == s_sid or str(it.get("id", "")).strip() == s_sid:
                return it
        except Exception:
            continue
    return None


def _receipt_filename_for_sale(sale: dict, sid: str) -> str:
    stamp = datetime.now().strftime("%Y-%m-%d_%Hh%M")
    raw_prefix = _t("server_receipt")
    if raw_prefix == "server_receipt":
        raw_prefix = _t("receipt")
    prefix = _slugify_short(raw_prefix, 16) or "receipt"

    # sugestÃ£o curta baseada em dados (quando fizer sentido)
    code = _slugify_short(str(sid or ""), 18)
    name = _slugify_short(str(sale.get("name") or sale.get("client_name") or ""), 22)

    parts = [prefix]
    if code:
        parts.append(code)
    if name and name not in parts:
        parts.append(name)

    base = "_".join([p for p in parts if p])[:48].rstrip("_")
    return f"{base}_{stamp}.pdf"


def _render_one_receipt_pdf(
    pdf: FPDF,
    sale: dict,
    sid: str,
    store: dict,
    img_dataurl: str | None = None,
    paper_w_mm: float = 58.0,
    paper_h_mm: float = 210.0,
) -> None:
    """Classic SSM receipt layout (58x210mm) rendered with fpdf2.

    IMPORTANT: This is the *legacy* layout (like 072... / 174... PDFs), not the HTML preview.
    """
    import tempfile
    import datetime as _dt

    W_MM = float(paper_w_mm or 58.0)
    H_MM = float(paper_h_mm or 210.0)
    MARGIN_L = 4.0
    MARGIN_R = 4.0
    CONTENT_W = max(10.0, W_MM - MARGIN_L - MARGIN_R)

    try:
        pdf.set_auto_page_break(auto=True, margin=8.0)
    except Exception:
        pass

    try:
        pdf.add_page(format=(W_MM, H_MM))
    except Exception:
        pdf.add_page()

    try:
        pdf.set_margins(MARGIN_L, 6.0, MARGIN_R)
    except Exception:
        pass

    # Base font
    try:
        pdf.set_font("Helvetica", "", 10)
    except Exception:
        pdf.set_font("Arial", "", 10)

    def tr(key: str) -> str:
        try:
            return _t(key)
        except Exception:
            return key

    def set_font(bold: bool = False, size: int = 10):
        try:
            pdf.set_font("Helvetica", "B" if bold else "", size)
        except Exception:
            pdf.set_font("Arial", "B" if bold else "", size)

    def write_center(txt: str, bold: bool = False, size: int = 10) -> None:
        set_font(bold, size)
        pdf.set_x(MARGIN_L)
        pdf.multi_cell(CONTENT_W, 4, str(txt or ""), align="C")

    def write_left(txt: str, bold: bool = False, size: int = 10) -> None:
        set_font(bold, size)
        pdf.set_x(MARGIN_L)
        pdf.multi_cell(CONTENT_W, 4, str(txt or ""), align="L")

    def dashed_sep() -> None:
        y = pdf.get_y() + 1.5
        x1 = MARGIN_L
        x2 = MARGIN_L + CONTENT_W
        try:
            if hasattr(pdf, "dashed_line"):
                pdf.dashed_line(x1, y, x2, y, 1, 1)  # type: ignore[attr-defined]
            else:
                pdf.line(x1, y, x2, y)
        except Exception:
            try:
                pdf.line(x1, y, x2, y)
            except Exception:
                pass
        pdf.ln(3.2)

    def parse_dt(raw) -> _dt.datetime | None:
        if raw is None:
            return None
        if isinstance(raw, _dt.datetime):
            return raw
        if isinstance(raw, (int, float)):
            try:
                return _dt.datetime.fromtimestamp(raw)
            except Exception:
                return None
        s = str(raw).strip()
        if not s:
            return None
        fmts = [
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y-%m-%d",
            "%d/%m/%Y %H:%M:%S",
            "%d/%m/%Y %H:%M",
            "%d/%m/%Y",
        ]
        for fmt in fmts:
            try:
                return _dt.datetime.strptime(s, fmt)
            except Exception:
                pass
        # strip timezone
        try:
            s2 = s.replace("Z", "")
            if "+" in s2:
                s2 = s2.split("+", 1)[0].strip()
            if "-" in s2[10:]:
                s2 = s2.rsplit("-", 1)[0].strip()
            for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                try:
                    return _dt.datetime.strptime(s2, fmt)
                except Exception:
                    pass
        except Exception:
            pass
        return None

    def locale_code() -> str:
        try:
            loc = str(get_locale() or "en").lower().replace("_", "-")
            return loc
        except Exception:
            return "en"

    def money(v) -> str:
        try:
            n = float(v)
        except Exception:
            n = 0.0
        s = f"{n:,.2f}"
        loc = locale_code()
        if loc.startswith(("pt", "es")):
            s = s.replace(",", "X").replace(".", ",").replace("X", ".")
            return f"R$ {s}"
        return f"$ {s}"

    # --- Image / Logo ---
    if not img_dataurl:
        # fallback from business settings (if any)
        try:
            img_dataurl = (_load_business().get("logo_dataurl") or "").strip() or None
        except Exception:
            img_dataurl = None

    if img_dataurl:
        try:
            img_bytes, ext = _dataurl_to_image_bytes(img_dataurl)
            if img_bytes:
                suf = ".png" if (ext or "").lower() not in ("jpg", "jpeg") else ".jpg"
                tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suf)
                tmp.write(img_bytes)
                tmp.close()

                x = MARGIN_L
                y = pdf.get_y()
                w = CONTENT_W
                try:
                    pdf.image(tmp.name, x=x, y=y, w=w)
                except Exception:
                    pass
                try:
                    os.unlink(tmp.name)
                except Exception:
                    pass

                # move down below image (approx)
                pdf.ln(62)
        except Exception:
            pass

    # --- Header (store) ---
    store_name = (store.get("name") or store.get("business_name") or "").strip()
    store_phone = (store.get("phone") or store.get("tel") or "").strip()
    addr1 = (store.get("addr1") or store.get("address") or store.get("addr") or "").strip()
    ziptax = (store.get("ziptax") or "").strip()

    if store_name:
        write_center(store_name, bold=True)
    if store_phone:
        write_center(store_phone)
    if addr1:
        write_center(addr1)
    if ziptax:
        write_center(ziptax)

    dashed_sep()

    # --- CLIENT block ---
    write_center(f"{tr('CLIENT')}:".rstrip(), bold=True)
    code = str(sale.get("code") or sale.get("client_code") or "").strip()
    name = str(sale.get("name") or sale.get("client_name") or "").strip()
    if code:
        write_center(f"{tr('CODE')}: {code}")
    if name:
        write_center(f"{tr('NAME')}: {name}")

    dashed_sep()

    # --- SALE block ---
    write_center(f"{tr('SALE')}:".rstrip(), bold=True)
    prod = str(sale.get("product") or sale.get("item") or "").strip()
    desc = str(sale.get("description") or "").strip()
    if prod:
        write_center(f"{tr('PRODUCT')}: {prod}")
    if desc:
        write_center(f"{tr('DESCRIPTION')}: {desc}")

    # price + discount
    price = sale.get("price")
    final_price = sale.get("final_price") or sale.get("final_amount") or sale.get("final")
    discount = sale.get("discount")

    try:
        p = float(price)
    except Exception:
        p = None
    try:
        fp = float(final_price) if final_price is not None and str(final_price).strip() != "" else None
    except Exception:
        fp = None
    try:
        disc = float(discount) if discount is not None and str(discount).strip() != "" else 0.0
    except Exception:
        disc = 0.0

    if p is not None:
        if fp is not None and fp != p and disc > 0:
            # original
            write_center(f"{tr('PRICE')}: {money(p)}")
            # strike line across last row
            try:
                y = pdf.get_y() - 2.0
                x1 = MARGIN_L + 10
                x2 = MARGIN_L + CONTENT_W - 10
                pdf.line(x1, y, x2, y)
            except Exception:
                pass
            write_center(money(fp), bold=True)
        else:
            write_center(f"{tr('PRICE')}: {money(p)}", bold=True)

    dashed_sep()

    # --- Date footer ---
    created_raw = sale.get("created_at") or sale.get("created") or sale.get("date") or ""
    dt = parse_dt(created_raw)
    if dt:
        loc = locale_code()
        if loc.startswith(("pt", "es")):
            ds = dt.strftime("%d/%m/%Y %H:%M")
        else:
            ds = dt.strftime("%Y-%m-%d %H:%M")
        write_center(f"{tr('Date')}: {ds}")




@app.post("/receipt/<sid>")
def receipt_single(sid: str):
    """
    Gera PDF de recibo para uma venda especÃ­fica (usado pelo Sales -> Print receipt).
    Retorna JSON com token + download_url.
    """
    try:
        _bin_gc()

        sale = _find_sale_by_id(sid)
        if not sale:
            return jsonify({"ok": False, "error": _t("Sale not found.")}), 404

        # dados da loja vindo do preview (FormData)
        store = {
            "name": (request.form.get("store_name") or "").strip(),
            "phone": (request.form.get("store_phone") or "").strip(),
            "addr1": (request.form.get("store_addr1") or "").strip(),
            "ziptax": (request.form.get("store_ziptax") or "").strip(),
        }
        img_dataurl = (request.form.get("img_dataurl") or "").strip() or None
        FPDF = _get_FPDF()
        pdf = FPDF()
        _render_one_receipt_pdf(pdf, sale, str(sid), store, img_dataurl=img_dataurl, paper_w_mm=58.0, paper_h_mm=210.0)

        pdf_bytes = _pdf_bytes(pdf)
        filename = _receipt_filename_for_sale(sale, str(sid))

        token = _bin_put(pdf_bytes, filename, "application/pdf", ttl=600)
        return jsonify({
            "ok": True,
            "token": token,
            "filename": filename,
            "download_url": url_for("download_token", token=token, _external=True),
        })
    except Exception as e:
        app.logger.exception("receipt_single failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/receipt/batch")
def receipt_batch():
    try:
        _bin_gc()

        ids: list[str] = []
        data = request.get_json(silent=True)
        if isinstance(data, dict) and isinstance(data.get("ids"), list):
            ids = [str(x).strip() for x in data["ids"] if str(x).strip()]
        if not ids:
            ids = [str(x).strip() for x in request.form.getlist("ids") + request.values.getlist("ids") if str(x).strip()]

        ids = list(dict.fromkeys(ids))
        if not ids:
            return jsonify({"ok": False, "error": _t("No selection.")}), 400

        store = {
            "name": (request.form.get("store_name") or "").strip(),
            "phone": (request.form.get("store_phone") or "").strip(),
            "addr1": (request.form.get("store_addr1") or "").strip(),
            "ziptax": (request.form.get("store_ziptax") or "").strip(),
        }
        img_dataurl = (request.form.get("img_dataurl") or "").strip() or None
        FPDF = _get_FPDF()
        # Mesmo construtor do /receipt/<sid>: cada pagina define seu proprio
        # formato (58x210) dentro de _render_one_receipt_pdf, entao nao ha
        # motivo para um tamanho de pagina default diferente aqui.
        pdf = FPDF()
        wrote_any = False
        for sid in ids:
            sale = _find_sale_by_id(sid)
            if sale:
                _render_one_receipt_pdf(pdf, sale, str(sid), store, img_dataurl=img_dataurl, paper_w_mm=58.0, paper_h_mm=210.0)
                wrote_any = True

        if not wrote_any:
            return jsonify({"ok": False, "error": _t("No matching sales.")}), 404

        pdf_bytes = _pdf_bytes(pdf)

        stamp = datetime.now().strftime("%Y-%m-%d_%Hh%M")
        raw_prefix = _t("server_receipt")
        if raw_prefix == "server_receipt":
            raw_prefix = _t("receipt")
        prefix = _slugify_short(raw_prefix, 16) or "receipt"
        filename = f"{prefix}_batch_{stamp}.pdf"
        token = _bin_put(pdf_bytes, filename, "application/pdf", ttl=600)

        return jsonify({
            "ok": True,
            "token": token,
            "filename": filename,
            "download_url": url_for("download_token", token=token, _external=True),
        })
    except Exception as e:
        app.logger.exception("receipt_batch failed")
        return jsonify({"ok": False, "error": str(e)}), 500


# --------------------------------------------------------------------------------------
# AI Assistant (Desktop-first — Groq Cloud + Prompt Caching + Read/Write Data Tools + Whisper STT)
# --------------------------------------------------------------------------------------
_API_POOL_CACHE: dict[str, Any] = {
    "ts": 0.0,
    "rows": [],
    "disabled_env": set(),
    "removed_env": set(),
    "default_model": "",
}
_API_POOL_CACHE_TTL = 15.0


def _invalidate_api_cache() -> None:
    _API_POOL_CACHE["ts"] = 0.0


def _mask_api_key(raw: str) -> str:
    k = str(raw or "").strip()
    if not k:
        return ""
    if len(k) <= 10:
        return "••••••"
    return f"{k[:7]}••••{k[-4:]}"


def _load_api_pool_state(force: bool = False) -> dict[str, Any]:
    now = _time.time()
    if (not force) and (now - float(_API_POOL_CACHE.get("ts") or 0.0) < _API_POOL_CACHE_TTL):
        return _API_POOL_CACHE
    rows: list[dict] = []
    disabled_env: set[str] = set()
    removed_env: set[str] = set()
    default_model = ""
    if _use_postgres():
        try:
            rows = _pg.list_managed_api_keys()
        except Exception:
            rows = []
        try:
            raw_dis = _pg.get_system_config("disabled_env_key_hashes", [])
            if isinstance(raw_dis, list):
                disabled_env = {str(x).strip() for x in raw_dis if str(x).strip()}
        except Exception:
            disabled_env = set()
        try:
            raw_rem = _pg.get_system_config("removed_env_key_hashes", [])
            if isinstance(raw_rem, list):
                removed_env = {str(x).strip() for x in raw_rem if str(x).strip()}
        except Exception:
            removed_env = set()
        try:
            raw_mod = _pg.get_system_config("default_groq_model", "")
            if isinstance(raw_mod, dict):
                default_model = str(raw_mod.get("model") or "").strip()
            elif isinstance(raw_mod, str):
                default_model = raw_mod.strip()
        except Exception:
            default_model = ""
    _API_POOL_CACHE["ts"] = now
    _API_POOL_CACHE["rows"] = rows
    _API_POOL_CACHE["disabled_env"] = disabled_env
    _API_POOL_CACHE["removed_env"] = removed_env
    _API_POOL_CACHE["default_model"] = default_model
    return _API_POOL_CACHE


def _get_default_groq_model() -> str:
    st_pool = _load_api_pool_state()
    override = str(st_pool.get("default_model") or "").strip()
    return override or _ai.DEFAULT_GROQ_MODEL


def _resolve_effective_resend_key() -> str:
    st_pool = _load_api_pool_state()
    for r in st_pool.get("rows") or []:
        if r.get("provider") == "resend" and r.get("enabled") and r.get("api_key"):
            return str(r["api_key"]).strip()
    env_key = (os.environ.get("RESEND_API_KEY") or "").strip()
    blocked_env = (st_pool.get("disabled_env") or set()) | (st_pool.get("removed_env") or set())
    if env_key and _ai._key_id(env_key) in blocked_env:
        return ""
    return env_key


_mailer.set_resend_key_resolver(_resolve_effective_resend_key)


def _get_effective_groq_keys() -> tuple[list[str], bool, str]:
    """Return (api_keys_pool, from_server_env, masked_user_key)."""
    st = _load_settings() or {}
    user_key = str(st.get("groq_api_key") or "").strip()
    masked = _mask_api_key(user_key) if user_key else ""
    st_pool = _load_api_pool_state()
    db_keys = [
        str(r["api_key"]).strip()
        for r in (st_pool.get("rows") or [])
        if r.get("provider") == "groq" and r.get("enabled") and r.get("api_key")
    ]
    blocked_env = (st_pool.get("disabled_env") or set()) | (st_pool.get("removed_env") or set())
    raw_env_keys = _ai.parse_groq_api_keys(
        os.environ.get("GROQ_API_KEY") or "",
        os.environ.get("GROQ_API_KEYS") or "",
    )
    env_keys = [k for k in raw_env_keys if _ai._key_id(k) not in blocked_env]
    pool = _ai.parse_groq_api_keys(user_key, db_keys, env_keys)
    return pool, bool((db_keys or env_keys) and not user_key), masked


def _get_effective_groq_key() -> tuple[str, bool, str]:
    """Return (primary_api_key, from_server_env, masked_user_key)."""
    pool, from_env, masked = _get_effective_groq_keys()
    return (pool[0] if pool else ""), from_env, masked


def _ai_norm(text: str) -> str:
    s = unicodedata.normalize("NFD", str(text or ""))
    return re.sub(r"\s+", " ", "".join(ch for ch in s if unicodedata.category(ch) != "Mn")).lower().strip()


def _ai_phonetic_word(word: str) -> str:
    """Portuguese/Multilingual phonetic key for fuzzy name & product matching
    (e.g. 'Manhãs' == 'Manhães', 'Thiago' == 'Tiago', 'Souza' == 'Sousa',
    'Cheyene' == 'Cheyenne', 'Phelipe' == 'Felipe', 'Luiz' == 'Luis')."""
    w = re.sub(r"[^a-z0-9]", "", _ai_norm(word))
    if not w:
        return ""
    # Digraphs & silent H
    w = w.replace("ph", "f").replace("th", "t").replace("sh", "x").replace("ch", "x")
    w = w.replace("lh", "l").replace("nh", "n")
    w = w.replace("h", "")
    # Common vowel/diphthong & nasal endings (e.g. manhaes -> manhas, guimaraes -> guimaras)
    w = w.replace("y", "i").replace("w", "v")
    w = re.sub(r"aes$", "as", w)
    w = re.sub(r"oes$", "os", w)
    w = re.sub(r"aos$", "as", w)
    w = re.sub(r"ae", "a", w)
    w = re.sub(r"oe", "o", w)
    # Consonant phonetic unification
    w = re.sub(r"qu(?=[ei])", "k", w)
    w = re.sub(r"sc(?=[ei])", "s", w)
    w = re.sub(r"xc(?=[ei])", "s", w)
    w = re.sub(r"c(?=[ei])", "s", w)
    w = w.replace("c", "k").replace("q", "k")
    w = re.sub(r"g(?=[ei])", "j", w)
    w = w.replace("z", "s")
    # Collapse consecutive duplicate characters (Cheyenne -> cheiene, Camilla -> kamila)
    w = re.sub(r"(.)\1+", r"\1", w)
    return w


def _ai_phonetic_text(text: str) -> str:
    tokens = [t for t in re.split(r"[^a-z0-9]+", _ai_norm(text)) if t]
    return " ".join(_ai_phonetic_word(t) for t in tokens if _ai_phonetic_word(t))


def _ai_fuzzy_score(query: str, candidate: str) -> float:
    """Combined character + phonetic similarity score in [0.0, 1.0]."""
    from difflib import SequenceMatcher

    qn = _ai_norm(query)
    cn = _ai_norm(candidate)
    if not qn or not cn:
        return 0.0
    if qn in cn:
        return 1.0

    q_toks = [t for t in re.split(r"[^a-z0-9]+", qn) if len(t) >= 2]
    c_toks = [t for t in re.split(r"[^a-z0-9]+", cn) if len(t) >= 2]
    if not q_toks or not c_toks:
        return SequenceMatcher(None, qn, cn).ratio()

    qp = _ai_phonetic_text(qn)
    cp = _ai_phonetic_text(cn)
    char_full = SequenceMatcher(None, qn, cn).ratio()
    phon_full = SequenceMatcher(None, qp, cp).ratio() if (qp and cp) else 0.0

    # Token-by-token best match (handles middle names / partial queries cleanly)
    tok_scores: list[float] = []
    for qt in q_toks:
        qtp = _ai_phonetic_word(qt)
        best = 0.0
        for ct in c_toks:
            if qt == ct:
                best = 1.0
                break
            r_char = SequenceMatcher(None, qt, ct).ratio()
            ctp = _ai_phonetic_word(ct)
            r_phon = SequenceMatcher(None, qtp, ctp).ratio() if (qtp and ctp) else 0.0
            if qtp and ctp and qtp == ctp:
                r_phon = 0.98
            best = max(best, r_char, r_phon)
        tok_scores.append(best)

    tok_avg = sum(tok_scores) / len(tok_scores)
    tok_min = min(tok_scores)
    if len(tok_scores) > 1 and tok_min < 0.45:
        tok_avg *= 0.72

    return round(max(char_full, phon_full * 0.96, tok_avg * 0.98), 4)


def _exec_ai_tool(name: str, args: dict) -> dict:
    """Execute read/write SSM tools scoped strictly to the authenticated user."""
    try:
        _reload_sales_from_disk()
        sales_all = _get_sales()
        clients_all = _load_clients_db()

        def _clean_code(raw: str | None) -> str:
            return re.sub(r"^#+", "", str(raw or "").strip()).strip()

        def _sale_final(s: dict) -> float:
            amt = float(s.get("amount", 0) or 0)
            return float(s.get("final_amount") if s.get("final_amount") is not None else amt)

        if name == "get_summary":
            m_arg = args.get("month")
            y_arg = args.get("year")
            m_int = int(m_arg) if m_arg not in (None, "") else None
            y_int = int(y_arg) if y_arg not in (None, "") else None

            filtered = []
            for s in sales_all:
                dt = _as_dt(s.get("created_at"))
                if y_int and (not dt or dt.year != y_int):
                    continue
                if m_int and (not dt or dt.month != m_int):
                    continue
                filtered.append(s)

            gross = round(sum(float(s.get("amount", 0) or 0) for s in filtered), 2)
            final = round(sum(_sale_final(s) for s in filtered), 2)
            discount = round(max(0.0, gross - final), 2)

            # Aggregate 100% of filtered sales by product, client, and month server-side
            prod_totals: dict[str, list[float]] = {}
            client_stats: dict[str, dict] = {}
            month_stats: dict[str, list[float]] = {}
            clients_by_code = {str(c.get("code") or "").strip(): c for c in clients_all}

            for s in filtered:
                fval = _sale_final(s)
                p = str(s.get("product") or "").strip() or "(unnamed)"
                cur_p = prod_totals.setdefault(p, [0, 0.0])
                cur_p[0] += 1
                cur_p[1] += fval

                code = str(s.get("code") or "").strip()
                cname = str(s.get("name") or "").strip()
                if code and code in clients_by_code and clients_by_code[code].get("name"):
                    cname = str(clients_by_code[code]["name"]).strip()
                ckey = code or _ai_norm(cname) or "(unknown)"
                cs = client_stats.get(ckey)
                if not cs:
                    cs = {"code": code, "name": cname or code or "(unnamed)", "sales": 0, "total": 0.0, "products": []}
                    client_stats[ckey] = cs
                cs["sales"] += 1
                cs["total"] += fval
                if p and p != "(unnamed)" and p not in cs["products"] and len(cs["products"]) < 4:
                    cs["products"].append(p)

                dt = _as_dt(s.get("created_at"))
                if dt:
                    mk = dt.strftime("%Y-%m")
                    cm = month_stats.setdefault(mk, [0, 0.0])
                    cm[0] += 1
                    cm[1] += fval

            top_prods = [
                {"product": p, "count": int(v[0]), "total": round(v[1], 2)}
                for p, v in sorted(prod_totals.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True)[:10]
            ]
            top_by_sales = [
                {
                    "code": c["code"],
                    "name": c["name"],
                    "sales": int(c["sales"]),
                    "total": round(c["total"], 2),
                    "products": c["products"][:3],
                }
                for c in sorted(client_stats.values(), key=lambda x: (x["sales"], x["total"]), reverse=True)[:10]
            ]
            top_by_rev = [
                {
                    "code": c["code"],
                    "name": c["name"],
                    "sales": int(c["sales"]),
                    "total": round(c["total"], 2),
                    "products": c["products"][:3],
                }
                for c in sorted(client_stats.values(), key=lambda x: (x["total"], x["sales"]), reverse=True)[:10]
            ]
            monthly = [
                {"month": mk, "sales": int(v[0]), "final": round(v[1], 2)}
                for mk, v in sorted(month_stats.items(), key=lambda kv: (kv[1][1], kv[1][0]), reverse=True)[:12]
            ]
            biz_info = _load_business() or {}
            return {
                "ok": True,
                "business_name": str(biz_info.get("name") or "").strip(),
                "clients_total": len(clients_all),
                "sales_count": len(filtered),
                "gross": gross,
                "final": final,
                "discount": discount,
                "top_clients_by_sales": top_by_sales,
                "top_clients_by_revenue": top_by_rev,
                "top_products": top_prods,
                "monthly_breakdown": monthly,
                "_summary": _t("Summary loaded"),
            }

        if name == "search_sales":
            q = _ai_norm(_clean_code(args.get("q") or ""))
            m_int = int(args["month"]) if args.get("month") not in (None, "") else None
            y_int = int(args["year"]) if args.get("year") not in (None, "") else None
            sort_by = str(args.get("sort_by") or "recent").strip().lower()
            lim = max(1, min(int(args.get("limit") or 10), 20))

            q_tokens = [t for t in q.split(" ") if t] if q else []
            matched_raw = []
            pool_for_fuzzy = []
            for s in sales_all:
                dt = _as_dt(s.get("created_at"))
                if y_int and (not dt or dt.year != y_int):
                    continue
                if m_int and (not dt or dt.month != m_int):
                    continue
                pool_for_fuzzy.append(s)
                if q:
                    hay = _ai_norm(
                        f"{s.get('id','')} {s.get('code','')} {s.get('name','')} {s.get('product','')} {s.get('sale_description','')}"
                    )
                    if not (q in hay or (len(q_tokens) > 1 and all(t in hay for t in q_tokens))):
                        continue
                matched_raw.append(s)

            if sort_by == "oldest":
                matched_raw.sort(key=lambda r: _as_dt(r.get("created_at")) or datetime.min)
            elif sort_by == "amount_desc":
                matched_raw.sort(key=lambda r: _sale_final(r), reverse=True)
            elif sort_by == "amount_asc":
                matched_raw.sort(key=lambda r: _sale_final(r))
            else:
                matched_raw.sort(key=lambda r: _as_dt(r.get("created_at")) or datetime.min, reverse=True)

            matches = []
            for s in matched_raw[:lim]:
                dt = _as_dt(s.get("created_at"))
                amt = round(float(s.get("amount", 0) or 0), 2)
                fin = round(_sale_final(s), 2)
                matches.append({
                    "id": int(s.get("id", 0) or 0),
                    "code": str(s.get("code") or ""),
                    "client": re.sub(r"\s+", " ", str(s.get("name") or "")).strip(),
                    "product": re.sub(r"\s+", " ", str(s.get("product") or "")).strip(),
                    "desc": re.sub(r"\s+", " ", str(s.get("sale_description") or "")).strip()[:90],
                    "amt": amt,
                    "final": fin,
                    "date": dt.strftime("%Y-%m-%d %H:%M") if dt else "",
                })

            suggestions = []
            if q and not matched_raw:
                scored_sales = []
                for s in pool_for_fuzzy:
                    sc_name = _ai_fuzzy_score(q, str(s.get("name") or ""))
                    sc_prod = _ai_fuzzy_score(q, str(s.get("product") or ""))
                    sc = max(sc_name, sc_prod)
                    if sc >= 0.64:
                        scored_sales.append((sc, s))
                scored_sales.sort(key=lambda kv: (kv[0], _as_dt(kv[1].get("created_at")) or datetime.min), reverse=True)
                seen_sug = set()
                for sc, s in scored_sales:
                    key = (str(s.get("code") or ""), _ai_norm(str(s.get("name") or "")), _ai_norm(str(s.get("product") or "")))
                    if key in seen_sug:
                        continue
                    seen_sug.add(key)
                    dt = _as_dt(s.get("created_at"))
                    suggestions.append({
                        "id": int(s.get("id", 0) or 0),
                        "code": str(s.get("code") or ""),
                        "client": str(s.get("name") or ""),
                        "product": str(s.get("product") or ""),
                        "final": round(_sale_final(s), 2),
                        "date": dt.strftime("%Y-%m-%d %H:%M") if dt else "",
                        "similarity": sc,
                    })
                    if len(suggestions) >= 5:
                        break

            out_res = {
                "ok": True,
                "total_matches": len(matched_raw),
                "count": len(matches),
                "sales": matches,
                "_summary": f"{_t('Sales')}: {len(matched_raw)}",
            }
            if suggestions:
                out_res["suggestions"] = suggestions
            return out_res

        if name == "search_clients":
            q = _ai_norm(_clean_code(args.get("q") or ""))
            q_tokens = [t for t in q.split(" ") if t] if q else []
            sort_by = str(args.get("sort_by") or "recent").strip().lower()
            lim = max(1, min(int(args.get("limit") or 10), 20))

            # Compute live sales count and total spent per client from sales_all
            s_cnt: dict[str, int] = defaultdict(int)
            s_tot: dict[str, float] = defaultdict(float)
            for s in sales_all:
                c_code = str(s.get("code") or "").strip()
                if c_code:
                    s_cnt[c_code] += 1
                    s_tot[c_code] += _sale_final(s)

            def _blank_or(val: str, max_len: int = 0) -> str:
                txt = str(val or "").strip()
                if max_len > 0:
                    txt = txt[:max_len]
                return txt if txt else _t("(Blank)")

            def _enrich_client(c: dict) -> dict:
                code = str(c.get("code") or "").strip()
                cnt_val = s_cnt.get(code, int(c.get("sales_count", 0) or 0))
                tot_val = round(s_tot.get(code, 0.0), 2)
                return {
                    "code": code,
                    "name": re.sub(r"\s+", " ", str(c.get("name") or "")).strip(),
                    "contact": _blank_or(re.sub(r"\s+", " ", str(c.get("contact") or "")).strip()),
                    "addr": _blank_or(re.sub(r"\s+", " ", str(c.get("address") or "")).strip(), 160),
                    "desc": _blank_or(str(c.get("client_description") or "").strip(), 600),
                    "sales": cnt_val,
                    "total_spent": tot_val,
                    "_dt": _as_dt(c.get("created_at")) or datetime.min,
                }

            enriched = []
            for c in clients_all:
                if q:
                    hay = _ai_norm(
                        f"{c.get('code','')} {c.get('name','')} {c.get('contact','')} {c.get('address','')} {c.get('client_description','')}"
                    )
                    if not (q in hay or (len(q_tokens) > 1 and all(t in hay for t in q_tokens))):
                        continue
                enriched.append(_enrich_client(c))

            if sort_by == "sales_desc":
                enriched.sort(key=lambda x: (x["sales"], x["total_spent"]), reverse=True)
            elif sort_by == "revenue_desc":
                enriched.sort(key=lambda x: (x["total_spent"], x["sales"]), reverse=True)
            elif sort_by == "name":
                enriched.sort(key=lambda x: _ai_norm(x["name"]))
            else:
                enriched.sort(key=lambda x: x["_dt"], reverse=True)

            out_list = [{k: v for k, v in item.items() if k != "_dt"} for item in enriched[:lim]]

            suggestions = []
            if q and not enriched:
                scored_clients = []
                for c in clients_all:
                    cname = str(c.get("name") or "")
                    sc = _ai_fuzzy_score(q, cname)
                    if sc >= 0.64:
                        item = _enrich_client(c)
                        scored_clients.append((sc, item))
                scored_clients.sort(key=lambda kv: (kv[0], kv[1]["sales"], kv[1]["total_spent"]), reverse=True)
                for sc, item in scored_clients[:5]:
                    sug = {k: v for k, v in item.items() if k != "_dt"}
                    sug["similarity"] = sc
                    suggestions.append(sug)

            out_res = {
                "ok": True,
                "total_matches": len(enriched),
                "count": len(out_list),
                "clients": out_list,
                "_summary": f"{_t('Clients')}: {len(enriched)}",
            }
            if suggestions:
                out_res["suggestions"] = suggestions
            return out_res

        if name == "get_business":
            b = _load_business() or {}
            blank = _t("(Blank)")
            return {
                "ok": True,
                "name": str(b.get("name") or "").strip() or blank,
                "phone": str(b.get("phone") or "").strip() or blank,
                "addr1": str(b.get("addr1") or "").strip() or blank,
                "tax_id": str(b.get("tax_id") or "").strip() or blank,
                "_summary": _t("Business"),
            }

        if name == "create_sale":
            client_q = _clean_code(args.get("client") or "")
            product = str(args.get("product") or "").strip()
            desc = str(args.get("description") or "").strip()
            amount = round(float(args.get("amount") or 0), 2)
            fin_raw = args.get("final_amount")
            final_amount = round(float(fin_raw), 2) if fin_raw not in (None, "") else amount
            if not client_q or not product or amount <= 0:
                return {"ok": False, "error": "client, product, and positive amount are required."}
            if final_amount < 0 or final_amount > amount:
                final_amount = amount

            matched = None
            q_norm = _ai_norm(client_q)
            for c in clients_all:
                if str(c.get("code") or "").strip() == client_q or _ai_norm(c.get("name") or "") == q_norm:
                    matched = c
                    break
            if not matched:
                for c in clients_all:
                    if q_norm and q_norm in _ai_norm(c.get("name") or ""):
                        matched = c
                        break

            now_dt = datetime.now()
            if matched:
                code = str(matched.get("code") or "")
                cname = str(matched.get("name") or client_q)
                caddr = str(matched.get("address") or "")
                ccont = str(matched.get("contact") or "")
                cdesc = str(matched.get("client_description") or "")
            else:
                code = generate_unique_code()
                cname = client_q
                caddr = ""
                ccont = ""
                cdesc = ""
                clients_all.append({
                    "code": code,
                    "name": cname,
                    "address": caddr,
                    "contact": ccont,
                    "client_description": cdesc,
                    "sales_count": 1,
                    "created_at": now_dt.isoformat(),
                })
                if not _save_clients_db(clients_all):
                    return {"ok": False, "error": "Failed to save new client."}

            sid = _alloc_sale_id()
            new_sale = {
                "id": sid,
                "code": code,
                "name": cname,
                "address": caddr,
                "contact": ccont,
                "client_description": cdesc,
                "product": product,
                "sale_description": desc,
                "amount": amount,
                "final_amount": final_amount,
                "created_at": now_dt,
            }
            sales_all.append(new_sale)
            _set_sales(sales_all, sid + 1)
            if not _save_sales():
                return {"ok": False, "error": "Failed to save sale."}
            return {
                "ok": True,
                "sale_id": sid,
                "code": code,
                "client": cname,
                "product": product,
                "amount": amount,
                "final_amount": final_amount,
                "_summary": f"{_t('New Sale')} #{sid} ({cname})",
            }

        if name == "update_sale":
            sid = int(str(args.get("sale_id") or "0").lstrip("#") or 0)
            target = next((s for s in sales_all if int(s.get("id", 0) or 0) == sid), None)
            if not target:
                return {"ok": False, "error": f"Sale #{sid} not found."}
            if "product" in args and args["product"] is not None:
                target["product"] = str(args["product"]).strip()
            if "description" in args and args["description"] is not None:
                target["sale_description"] = str(args["description"]).strip()
            if "amount" in args and args["amount"] not in (None, ""):
                new_amt = round(float(args["amount"]), 2)
                old_amt = float(target.get("amount", 0) or 0)
                old_fin = _sale_final(target)
                target["amount"] = new_amt
                if "final_amount" not in args and abs(old_fin - old_amt) < 0.005:
                    target["final_amount"] = new_amt
            if "final_amount" in args and args["final_amount"] not in (None, ""):
                target["final_amount"] = round(float(args["final_amount"]), 2)
            if not _save_sales():
                return {"ok": False, "error": "Failed to save sale changes."}
            return {
                "ok": True,
                "sale_id": sid,
                "client": target.get("name"),
                "product": target.get("product"),
                "description": target.get("sale_description"),
                "amount": target.get("amount"),
                "final_amount": target.get("final_amount"),
                "_summary": f"{_t('Edit')} #{sid}",
            }

        if name == "delete_sale":
            sid = int(str(args.get("sale_id") or "0").lstrip("#") or 0)
            for idx, s in enumerate(sales_all):
                if int(s.get("id", 0) or 0) == sid:
                    removed = sales_all.pop(idx)
                    _set_sales(sales_all)
                    if not _save_sales():
                        return {"ok": False, "error": "Failed to delete sale."}
                    return {
                        "ok": True,
                        "deleted_sale_id": sid,
                        "client": removed.get("name"),
                        "product": removed.get("product"),
                        "_summary": f"{_t('Delete')} #{sid}",
                    }
            return {"ok": False, "error": f"Sale #{sid} not found."}

        if name == "create_client":
            cname = str(args.get("name") or "").strip()
            if not cname:
                return {"ok": False, "error": "Client name is required."}
            code = generate_unique_code()
            clients_all.append({
                "code": code,
                "name": cname,
                "contact": str(args.get("contact") or "").strip(),
                "address": str(args.get("address") or "").strip(),
                "client_description": str(args.get("description") or "").strip(),
                "sales_count": 0,
                "created_at": datetime.now().isoformat(),
            })
            if not _save_clients_db(clients_all):
                return {"ok": False, "error": "Failed to save client."}
            return {
                "ok": True,
                "code": code,
                "name": cname,
                "_summary": f"{_t('New client')} #{code} ({cname})",
            }

        if name == "update_client":
            code = _clean_code(args.get("code") or "")
            expected_name = str(args.get("expected_name") or "").strip()
            target = next((c for c in clients_all if str(c.get("code") or "").strip() == code), None)
            if not target:
                # Also allow fallback lookup by exact name if model passed a name in `code`
                q_norm = _ai_norm(code)
                target = next((c for c in clients_all if _ai_norm(c.get("name") or "") == q_norm), None)
                if target:
                    code = str(target.get("code") or "").strip()
            if not target:
                return {"ok": False, "error": f"Client #{code} not found."}

            # Safety guard: prevent accidentally overwriting the wrong client when expected_name mismatches!
            old_name = str(target.get("name") or "")
            if expected_name and _ai_fuzzy_score(expected_name, old_name) < 0.55:
                return {
                    "ok": False,
                    "error": (
                        f"Safety check blocked edit: code #{code} belongs to '{old_name}', "
                        f"not '{expected_name}'. Call search_clients first to get the exact code for '{expected_name}'."
                    ),
                }

            old_addr = str(target.get("address") or "")
            old_cont = str(target.get("contact") or "")
            old_desc = str(target.get("client_description") or "")

            def _clean_optional_edit(val: Any, fallback: str) -> str:
                if val is None:
                    return fallback
                s_val = str(val).strip()
                if s_val.lower() in ("(vago)", "(blank)", "(vacío)", "(vide)", "(leer)", "(vuoto)"):
                    return ""
                return s_val

            new_name = str(args["name"]).strip() if args.get("name") is not None else old_name
            new_addr = _clean_optional_edit(args.get("address"), old_addr)
            new_cont = _clean_optional_edit(args.get("contact"), old_cont)
            new_desc = _clean_optional_edit(args.get("description"), old_desc)

            # Persist BOTH in clients table AND across all linked sales in PostgreSQL/disk!
            target["name"] = new_name
            target["address"] = new_addr
            target["contact"] = new_cont
            target["client_description"] = new_desc
            ok_c = _save_clients_db(clients_all)

            update_client_everywhere(code, new_name, new_addr, new_cont, new_desc)
            ok_s = _save_sales()
            if not (ok_c and ok_s):
                return {"ok": False, "error": "Failed to persist client changes to database."}
            return {
                "ok": True,
                "code": code,
                "name": new_name,
                "contact": new_cont,
                "address": new_addr,
                "description": new_desc,
                "previous": {
                    "name": old_name,
                    "contact": old_cont,
                    "address": old_addr,
                    "description": old_desc,
                },
                "_summary": f"{_t('Edit')} #{code} ({new_name})",
            }

        if name == "delete_client":
            code = _clean_code(args.get("code") or "")
            if not re.fullmatch(r"\d{6}", code):
                return {"ok": False, "error": "Invalid 6-digit client code."}
            existed = any(str(c.get("code") or "").strip() == code for c in clients_all)
            sales_new = [s for s in sales_all if str(s.get("code") or "").strip() != code]
            if len(sales_new) != len(sales_all):
                _set_sales(sales_new)
                if not _save_sales():
                    return {"ok": False, "error": "Failed to delete client sales."}
            clients_new = [c for c in _load_clients_db() if str(c.get("code") or "").strip() != code]
            if not existed and len(sales_new) == len(sales_all):
                return {"ok": False, "error": f"Client #{code} not found."}
            if not _save_clients_db(clients_new):
                return {"ok": False, "error": "Failed to delete client."}
            return {
                "ok": True,
                "deleted_code": code,
                "_summary": f"{_t('Delete')} #{code}",
            }

        if name == "update_business":
            b = _load_business() or {}
            for k in ("name", "phone", "addr1", "tax_id"):
                if k in args and args[k] is not None:
                    b[k] = str(args[k]).strip()
            _save_business(b)
            return {
                "ok": True,
                "name": b.get("name", ""),
                "phone": b.get("phone", ""),
                "addr1": b.get("addr1", ""),
                "tax_id": b.get("tax_id", ""),
                "_summary": f"{_t('Business')} ✓",
            }

        return {"ok": False, "error": f"Unknown tool: {name}"}
    except Exception as e:
        app.logger.exception("AI tool %s failed", name)
        return {"ok": False, "error": str(e)}


@app.get("/ai", endpoint="ai_chat_page")
def ai_chat_page():
    api_key, from_env, masked = _get_effective_groq_key()
    st = _load_settings() or {}
    saved_model = str(st.get("groq_model") or _ai.DEFAULT_GROQ_MODEL).strip()
    valid_ids = {m for m, _ in _ai.ALLOWED_MODELS}
    if saved_model not in valid_ids:
        saved_model = _ai.DEFAULT_GROQ_MODEL
    return render_template(
        "ai.html",
        ai_configured=bool(api_key),
        ai_has_server_key=bool(from_env),
        ai_key_masked=masked,
        ai_models=_ai.ALLOWED_MODELS,
        ai_selected_model=saved_model,
    )


@app.post("/api/ai/config", endpoint="api_ai_config")
@limiter.limit("20 per 5 minutes")
def api_ai_config():
    try:
        data = request.get_json(silent=True) or {}
        st = _load_settings() or {}
        if "api_key" in data:
            raw_key = str(data.get("api_key") or "").strip()
            if raw_key:
                st["groq_api_key"] = raw_key
            else:
                st.pop("groq_api_key", None)
        if "model" in data:
            m = str(data.get("model") or "").strip()
            valid_ids = {mid for mid, _ in _ai.ALLOWED_MODELS}
            if m in valid_ids:
                st["groq_model"] = m
        _save_settings(st)
        api_key, from_env, masked = _get_effective_groq_key()
        return jsonify({
            "ok": True,
            "configured": bool(api_key),
            "from_server_env": bool(from_env),
            "key_masked": masked,
            "model": st.get("groq_model") or _ai.DEFAULT_GROQ_MODEL,
        })
    except Exception as e:
        app.logger.exception("api_ai_config failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/ai/chat", endpoint="api_ai_chat")
@limiter.limit("30 per 5 minutes")
def api_ai_chat():
    rl_ok, _ = _hit_rate_limit("ai_chat", str(_current_user_id() or _client_ip()), 30, 300.0)
    if not rl_ok:
        return jsonify({"ok": False, "error": _t("Too many attempts. Please wait a moment and try again.")}), 429

    api_keys, _from_env, _masked = _get_effective_groq_keys()
    if not api_keys:
        return jsonify({"ok": False, "error": _t("AI Assistant is temporarily unavailable.")}), 503

    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    if not message:
        return jsonify({"ok": False, "error": _t("Empty message.")}), 400
    if len(message) > 2500:
        message = message[:2500]

    history = data.get("history") if isinstance(data.get("history"), list) else []
    st = _load_settings() or {}
    req_model = str(data.get("model") or st.get("groq_model") or _get_default_groq_model()).strip()
    lang_tag = str(get_locale() or _select_locale() or "en")

    def _on_model_selected(chosen_model: str) -> None:
        try:
            cm = str(chosen_model or "").strip()
            if cm and cm != st.get("groq_model"):
                st["groq_model"] = cm
                _save_settings(st)
        except Exception:
            pass

    @stream_with_context
    def _generate():
        ai_actor = (_current_user() or {}).get("email") or _client_ip()
        _audit_log("INFO", "ai", f"AI chat request (model={req_model}, len={len(message)})", actor=ai_actor)
        for evt_name, payload in _ai.stream_chat_with_tools(
            api_keys=api_keys,
            model=req_model,
            user_message=message,
            history=history,
            lang_tag=lang_tag,
            tool_executor=_exec_ai_tool,
            on_model_selected=_on_model_selected,
        ):
            if evt_name == "ping":
                yield ": keepalive\n\n"
                continue
            if evt_name == "error" and isinstance(payload, dict):
                _audit_log("ERROR", "ai", f"AI error: {str(payload.get('error') or '')[:300]}", actor=ai_actor)
            yield f"event: {evt_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    resp = Response(_generate(), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache, no-transform"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@app.route("/api/ai/tts", methods=["GET", "POST"], endpoint="api_ai_tts")
@limiter.limit("180 per 5 minutes")
def api_ai_tts():
    if request.method == "GET":
        text = str(request.args.get("text") or "").strip()
    else:
        data = request.get_json(silent=True) or {}
        text = str(data.get("text") or "").strip()

    if not text:
        return jsonify({"ok": False, "error": _t("Empty message.")}), 400
    if len(text) > 900:
        text = text[:900].rsplit(" ", 1)[0]

    lang_tag = str(get_locale() or _select_locale() or "en")

    @stream_with_context
    def _stream_audio():
        try:
            for chunk in _ai.stream_speech_edge_tts(text=text, lang_tag=lang_tag):
                yield chunk
        except Exception:
            app.logger.exception("api_ai_tts stream failed")

    resp = Response(_stream_audio(), mimetype="audio/mpeg")
    resp.headers["Cache-Control"] = "private, max-age=3600"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@app.post("/api/ai/transcribe", endpoint="api_ai_transcribe")
@limiter.limit("25 per 5 minutes")
def api_ai_transcribe():
    rl_ok, _ = _hit_rate_limit("ai_stt", str(_current_user_id() or _client_ip()), 25, 300.0)
    if not rl_ok:
        return jsonify({"ok": False, "error": _t("Too many attempts. Please wait a moment and try again.")}), 429

    api_keys, _from_env, _masked = _get_effective_groq_keys()
    if not api_keys:
        return jsonify({"ok": False, "error": _t("AI Assistant is temporarily unavailable.")}), 503

    f = request.files.get("audio")
    if not f:
        return jsonify({"ok": False, "error": _t("No audio received.")}), 400

    raw = f.read(10 * 1024 * 1024 + 1)
    if len(raw) > 10 * 1024 * 1024:
        return jsonify({"ok": False, "error": _t("Audio file too large.")}), 413

    try:
        text = _ai.transcribe_audio_groq(
            api_keys=api_keys,
            audio_bytes=raw,
            filename=f.filename or "voice.wav",
            mime_type=f.mimetype or "audio/wav",
            lang_tag=str(get_locale() or _select_locale() or "en"),
        )
        return jsonify({"ok": True, "text": text})
    except Exception as e:
        app.logger.exception("api_ai_transcribe failed")
        return jsonify({"ok": False, "error": str(e)}), 502


def _ai_conv_file() -> Path:
    return DATA_DIR / "ai_conversations.json"


def _ai_conv_load_local() -> list[dict]:
    raw = _load_json(_ai_conv_file(), [])
    return raw if isinstance(raw, list) else []


def _ai_conv_save_local(items: list[dict]) -> None:
    _save_json(_ai_conv_file(), items)


@app.get("/api/ai/conversations", endpoint="api_ai_conversations_list")
def api_ai_conversations_list():
    try:
        if _use_postgres():
            uid = _current_user_id()
            if uid is None:
                return jsonify({"ok": False, "error": _t("Authentication required.")}), 401
            items = _pg.list_ai_conversations(uid, limit=40)
        else:
            items = sorted(
                _ai_conv_load_local(),
                key=lambda x: str(x.get("updated_at") or ""),
                reverse=True,
            )[:40]
            items = [
                {"id": str(x.get("id") or ""), "title": str(x.get("title") or ""), "updated_at": str(x.get("updated_at") or "")}
                for x in items
            ]
        return jsonify({"ok": True, "conversations": items})
    except Exception as e:
        app.logger.exception("api_ai_conversations_list failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.get("/api/ai/conversations/<cid>", endpoint="api_ai_conversation_get")
def api_ai_conversation_get(cid: str):
    try:
        cid = str(cid or "").strip()[:64]
        if _use_postgres():
            uid = _current_user_id()
            if uid is None:
                return jsonify({"ok": False, "error": _t("Authentication required.")}), 401
            conv = _pg.get_ai_conversation(uid, cid)
        else:
            conv = next((x for x in _ai_conv_load_local() if str(x.get("id") or "") == cid), None)
        if not conv:
            return jsonify({"ok": False, "error": "Not found"}), 404
        return jsonify({"ok": True, "conversation": conv})
    except Exception as e:
        app.logger.exception("api_ai_conversation_get failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/ai/conversations", endpoint="api_ai_conversation_save")
def api_ai_conversation_save():
    try:
        data = request.get_json(silent=True) or {}
        cid = str(data.get("id") or "").strip()[:64] or uuid4().hex[:16]
        msgs = data.get("messages") if isinstance(data.get("messages"), list) else []
        title = str(data.get("title") or "").strip()[:120]
        if not title:
            first_user = next((str(m.get("content") or "").strip() for m in msgs if isinstance(m, dict) and m.get("role") == "user"), "")
            title = (first_user[:48] + ("…" if len(first_user) > 48 else "")) if first_user else _t("New Chat")

        if _use_postgres():
            uid = _current_user_id()
            if uid is None:
                return jsonify({"ok": False, "error": _t("Authentication required.")}), 401
            conv = _pg.upsert_ai_conversation(uid, cid, title, msgs)
        else:
            items = _ai_conv_load_local()
            now_iso = datetime.now().isoformat()
            clean_msgs = [
                {"role": str(m.get("role")), "content": str(m.get("content") or "").strip()[:8000]}
                for m in msgs[-80:]
                if isinstance(m, dict) and m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
            ]
            conv = {"id": cid, "title": title, "messages": clean_msgs, "updated_at": now_iso}
            items = [x for x in items if str(x.get("id") or "") != cid]
            items.insert(0, conv)
            _ai_conv_save_local(items[:60])

        return jsonify({"ok": True, "conversation": conv})
    except Exception as e:
        app.logger.exception("api_ai_conversation_save failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.delete("/api/ai/conversations/<cid>", endpoint="api_ai_conversation_delete")
def api_ai_conversation_delete(cid: str):
    try:
        cid = str(cid or "").strip()[:64]
        if _use_postgres():
            uid = _current_user_id()
            if uid is None:
                return jsonify({"ok": False, "error": _t("Authentication required.")}), 401
            _pg.delete_ai_conversation(uid, cid)
        else:
            items = [x for x in _ai_conv_load_local() if str(x.get("id") or "") != cid]
            _ai_conv_save_local(items)
        return jsonify({"ok": True})
    except Exception as e:
        app.logger.exception("api_ai_conversation_delete failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/ai/export_table", endpoint="api_ai_export_table")
def api_ai_export_table():
    """Export any AI-generated table as a native .xlsx (openpyxl) or .csv file."""
    try:
        _bin_gc()
        data = request.get_json(silent=True) or {}
        raw_cols = data.get("columns") if isinstance(data.get("columns"), list) else []
        raw_rows = data.get("rows") if isinstance(data.get("rows"), list) else []
        req_fmt = str(data.get("format") or "xlsx").strip().lower()
        fmt = "csv" if req_fmt == "csv" else "xlsx"
        req_title = str(data.get("title") or "").strip()

        if not raw_cols or not raw_rows:
            return jsonify({"ok": False, "error": _t("No selection.")}), 400

        # Detect column types so .xlsx gets proper numeric formats and =SUM() totals
        col_defs: list[dict] = []
        code_re = re.compile(r"^#?\d{6}$")
        int_re = re.compile(r"^-?\d{1,9}$")
        money_re = re.compile(
            r"^(?:R\$|\$|€|£)?\s*-?\d{1,3}(?:[., \u00A0\u202F]\d{3})*(?:[.,]\d{2})$"
            r"|^(?:R\$|\$|€|£)\s*-?\d+(?:[.,]\d{1,2})?$"
        )

        for ci, lbl in enumerate(raw_cols[:24]):
            clean_lbl = str(lbl or f"Col {ci + 1}").strip()
            vals = [str(r[ci] if ci < len(r) else "").strip() for r in raw_rows if isinstance(r, list)]
            non_empty = [v for v in vals if v]
            lbl_low = _ai_norm(clean_lbl)
            ctype = "text"
            if non_empty:
                if any(k in lbl_low for k in ("cod", "id", "identif")) or all(code_re.match(v) for v in non_empty):
                    ctype = "code"
                elif all(money_re.match(v) for v in non_empty):
                    ctype = "money"
                elif all(int_re.match(v) for v in non_empty) and not any(k in lbl_low for k in ("tel", "fone", "phone", "contat")):
                    ctype = "int"
            col_defs.append({"key": f"c{ci}", "label": clean_lbl, "type": ctype})

        rows_dicts: list[dict] = []
        for r in raw_rows[:500]:
            if not isinstance(r, list):
                continue
            item = {}
            for ci, col in enumerate(col_defs):
                raw_v = str(r[ci] if ci < len(r) else "").strip()
                if col["type"] == "money":
                    clean_mv = re.sub(r"[\s\u00A0\u202F\u2009\u2007]+", "", raw_v)
                    item[col["key"]] = round(_parse_money_any(clean_mv), 2)
                elif col["type"] == "int":
                    try:
                        item[col["key"]] = int(re.sub(r"[^\d\-]", "", raw_v) or 0)
                    except Exception:
                        item[col["key"]] = 0
                else:
                    item[col["key"]] = raw_v
            rows_dicts.append(item)

        stamp = datetime.now().strftime("%Y-%m-%d_%Hh%M")
        base_stem = _slugify_short(req_title or _t("Spreadsheet"), 40) or "spreadsheet"
        filename = _sanitize_spreadsheet_filename(f"{base_stem}_{stamp}", f"spreadsheet_{stamp}.{fmt}", ext=f".{fmt}")

        if fmt == "xlsx":
            out_bytes = _build_xlsx_bytes(req_title or _t("Spreadsheet"), col_defs, rows_dicts, _t("Total"))
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            import csv as _csv
            import io as _io
            sio = _io.StringIO()
            w = _csv.writer(sio, lineterminator="\r\n")
            w.writerow([c["label"] for c in col_defs])
            for row in rows_dicts:
                w.writerow([f"{float(row[c['key']]):.2f}" if c["type"] == "money" else row[c["key"]] for c in col_defs])
            out_bytes = sio.getvalue().encode("utf-8-sig")
            mime = "text/csv; charset=utf-8"

        token = _bin_put(out_bytes, filename, mime, ttl=600)
        return jsonify({
            "ok": True,
            "filename": filename,
            "download_url": url_for("download_token", token=token, _external=True),
        })
    except Exception as e:
        app.logger.exception("api_ai_export_table failed")
        return jsonify({"ok": False, "error": str(e)}), 500


# --------------------------------------------------------------------------------------
# Admin Panel & Control Terminal (Restricted to ROOT_ADMIN_EMAIL + authorized admins)
# --------------------------------------------------------------------------------------
def _admin_actor() -> str:
    u = _current_user()
    if u and u.get("email"):
        return str(u["email"])
    return _pg.ROOT_ADMIN_EMAIL


def _admin_local_overview() -> dict:
    err_cnt = sum(1 for x in _MEM_LOGS if x.get("level") == "ERROR")
    sales_list, _ = _load_sales()
    clients_list = _load_clients_db()
    return {
        "total_users": 1,
        "total_admins": 1,
        "blocked_users": 0,
        "active_24h": 1,
        "pending_registrations": 0,
        "pending_logins": 0,
        "total_sales": len(sales_list),
        "total_clients": len(clients_list),
        "total_ai_chats": 0,
        "logs_24h": len(_MEM_LOGS),
        "errors_24h": err_cnt,
        "allowlist_count": 1,
    }


def _admin_system_info() -> dict:
    api_keys, _from_env, _masked = _get_effective_groq_keys()
    return {
        "cloud": _is_cloud_mode(),
        "postgres_ready": _use_postgres(),
        "email_configured": _mailer.is_email_configured(),
        "groq_keys_count": len(api_keys),
        "root_admin": _pg.ROOT_ADMIN_EMAIL,
        "env": "vercel" if IS_VERCEL else "local",
    }


def _admin_fetch_logs(limit: int = 100, after_id: int | None = None, level: str = "", category: str = "", search: str = "") -> list[dict]:
    if _use_postgres():
        return _pg.list_app_logs(
            limit=limit,
            after_id=after_id,
            level=level,
            category=category,
            search=search,
        )
    rows = list(_MEM_LOGS)
    if after_id and after_id > 0:
        rows = [r for r in rows if int(r.get("id") or 0) > after_id]
    lvl = (level or "").strip().upper()
    if lvl and lvl != "ALL":
        rows = [r for r in rows if str(r.get("level") or "").upper() == lvl]
    cat = (category or "").strip().lower()
    if cat and cat != "all":
        rows = [r for r in rows if str(r.get("category") or "").lower() == cat]
    q = (search or "").strip().lower()
    if q:
        rows = [
            r for r in rows
            if q in str(r.get("message") or "").lower()
            or q in str(r.get("actor") or "").lower()
            or q in str(r.get("category") or "").lower()
        ]
    return rows[-max(1, min(int(limit or 100), 300)):]


@app.get("/admin", endpoint="admin_page")
def admin_page():
    denied = _require_admin()
    if denied is not None:
        return denied
    return render_template("admin.html", ROOT_ADMIN_EMAIL=_pg.ROOT_ADMIN_EMAIL)


@app.get("/api/admin/overview", endpoint="api_admin_overview")
def api_admin_overview():
    denied = _require_admin()
    if denied is not None:
        return denied
    try:
        if _use_postgres():
            overview = _pg.admin_get_overview()
            admins = _pg.admin_list_admins()
            pending = _pg.admin_list_pending()
        else:
            overview = _admin_local_overview()
            admins = [{
                "email": _pg.ROOT_ADMIN_EMAIL,
                "is_root": True,
                "added_by": "system",
                "created_at": "",
                "registered": True,
                "user_id": 1,
                "name": "Local Dev",
            }]
            pending = {"registrations": [], "logins": []}
        return jsonify({
            "ok": True,
            "overview": overview,
            "admins": admins,
            "pending": pending,
            "system": _admin_system_info(),
        })
    except Exception as e:
        app.logger.exception("api_admin_overview failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.get("/api/admin/users", endpoint="api_admin_users")
def api_admin_users():
    denied = _require_admin()
    if denied is not None:
        return denied
    try:
        q = (request.args.get("q") or "").strip()
        filt = (request.args.get("filter") or "all").strip().lower()
        try:
            limit = int(request.args.get("limit") or 200)
        except Exception:
            limit = 200
        if _use_postgres():
            users = _pg.admin_list_users(search=q, filt=filt, limit=limit)
            admins = _pg.admin_list_admins()
            pending = _pg.admin_list_pending()
            overview = _pg.admin_get_overview()
        else:
            sales_list, _ = _load_sales()
            clients_list = _load_clients_db()
            users = [{
                "id": 1,
                "email": _pg.ROOT_ADMIN_EMAIL,
                "name": "Local Dev",
                "business_name": str((_load_business() or {}).get("name") or ""),
                "is_admin": True,
                "is_root_admin": True,
                "is_blocked": False,
                "sales_count": len(sales_list),
                "sales_total": round(sum(float(s.get("final_amount") or 0) for s in sales_list), 2),
                "clients_count": len(clients_list),
                "ai_chats_count": 0,
                "created_at": "",
                "last_seen_at": datetime.now(timezone.utc).isoformat(),
            }]
            admins = [{
                "email": _pg.ROOT_ADMIN_EMAIL,
                "is_root": True,
                "added_by": "system",
                "created_at": "",
                "registered": True,
                "user_id": 1,
                "name": "Local Dev",
            }]
            pending = {"registrations": [], "logins": []}
            overview = _admin_local_overview()
        return jsonify({
            "ok": True,
            "users": users,
            "admins": admins,
            "pending": pending,
            "overview": overview,
            "system": _admin_system_info(),
        })
    except Exception as e:
        app.logger.exception("api_admin_users failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/admin/admins", endpoint="api_admin_add_admin")
def api_admin_add_admin():
    denied = _require_admin()
    if denied is not None:
        return denied
    if not _use_postgres():
        return jsonify({"ok": False, "error": _t("Database not configured yet.")}), 503
    data = request.get_json(silent=True) or {}
    email_val = str(data.get("email") or "").strip().lower()
    if not _EMAIL_RE.match(email_val):
        return jsonify({"ok": False, "error": _t("Please enter a valid email address.")}), 400
    try:
        actor = _admin_actor()
        added = _pg.admin_add_admin(email_val, actor)
        _audit_log("ADMIN", "admin", f"Authorized admin email: {email_val}", actor=actor)
        return jsonify({"ok": True, "admin": added, "admins": _pg.admin_list_admins()})
    except Exception as e:
        app.logger.exception("api_admin_add_admin failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.delete("/api/admin/admins", endpoint="api_admin_remove_admin")
def api_admin_remove_admin():
    denied = _require_admin()
    if denied is not None:
        return denied
    if not _use_postgres():
        return jsonify({"ok": False, "error": _t("Database not configured yet.")}), 503
    data = request.get_json(silent=True) or {}
    email_val = str(data.get("email") or "").strip().lower()
    if not email_val:
        return jsonify({"ok": False, "error": _t("Please enter a valid email address.")}), 400
    if _pg.is_root_admin(email_val):
        return jsonify({"ok": False, "error": _t("Cannot remove the primary admin account.")}), 400
    try:
        actor = _admin_actor()
        ok = _pg.admin_remove_admin(email_val)
        if not ok:
            return jsonify({"ok": False, "error": _t("Admin not found.")}), 404
        _audit_log("ADMIN", "admin", f"Revoked admin email: {email_val}", actor=actor)
        return jsonify({"ok": True, "admins": _pg.admin_list_admins()})
    except Exception as e:
        app.logger.exception("api_admin_remove_admin failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/admin/users/<int:user_id>/toggle_admin", endpoint="api_admin_toggle_admin")
def api_admin_toggle_admin(user_id: int):
    denied = _require_admin()
    if denied is not None:
        return denied
    if not _use_postgres():
        return jsonify({"ok": False, "error": _t("Database not configured yet.")}), 503
    try:
        u = _pg.get_user_by_id(user_id)
        if not u:
            return jsonify({"ok": False, "error": _t("Account not found.")}), 404
        if u.get("is_root_admin"):
            return jsonify({"ok": False, "error": _t("Cannot change the primary admin account.")}), 400
        actor = _admin_actor()
        if u.get("is_admin"):
            _pg.admin_remove_admin(u["email"])
            _audit_log("ADMIN", "admin", f"Revoked admin from {u['email']} (id={user_id})", actor=actor)
            new_state = False
        else:
            _pg.admin_add_admin(u["email"], actor)
            _audit_log("ADMIN", "admin", f"Granted admin to {u['email']} (id={user_id})", actor=actor)
            new_state = True
        return jsonify({"ok": True, "is_admin": new_state, "admins": _pg.admin_list_admins()})
    except Exception as e:
        app.logger.exception("api_admin_toggle_admin failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/admin/users/<int:user_id>/toggle_block", endpoint="api_admin_toggle_block")
def api_admin_toggle_block(user_id: int):
    denied = _require_admin()
    if denied is not None:
        return denied
    if not _use_postgres():
        return jsonify({"ok": False, "error": _t("Database not configured yet.")}), 503
    try:
        u = _pg.get_user_by_id(user_id)
        if not u:
            return jsonify({"ok": False, "error": _t("Account not found.")}), 404
        if u.get("is_root_admin"):
            return jsonify({"ok": False, "error": _t("Cannot suspend the primary admin account.")}), 400
        new_blocked = not bool(u.get("is_blocked"))
        _pg.admin_set_blocked(user_id, new_blocked)
        actor = _admin_actor()
        action = "Suspended" if new_blocked else "Reactivated"
        _audit_log("ADMIN", "admin", f"{action} account {u['email']} (id={user_id})", actor=actor)
        return jsonify({"ok": True, "is_blocked": new_blocked})
    except ValueError as ve:
        return jsonify({"ok": False, "error": str(ve)}), 400
    except Exception as e:
        app.logger.exception("api_admin_toggle_block failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/admin/users/<int:user_id>/update", endpoint="api_admin_update_user")
def api_admin_update_user(user_id: int):
    denied = _require_admin()
    if denied is not None:
        return denied
    if not _use_postgres():
        return jsonify({"ok": False, "error": _t("Database not configured yet.")}), 503
    data = request.get_json(silent=True) or {}
    new_name = data.get("name")
    new_pw = data.get("password")
    pw_hash = None
    if new_pw is not None and str(new_pw) != "":
        if len(str(new_pw)) < 6:
            return jsonify({"ok": False, "error": _t("Password must be at least 6 characters.")}), 400
        pw_hash = generate_password_hash(str(new_pw))
    try:
        u = _pg.admin_update_user(
            user_id,
            name=str(new_name).strip() if new_name is not None else None,
            password_hash=pw_hash,
        )
        if not u:
            return jsonify({"ok": False, "error": _t("Account not found.")}), 404
        actor = _admin_actor()
        changed = []
        if new_name is not None:
            changed.append("name")
        if pw_hash is not None:
            changed.append("password")
        _audit_log("ADMIN", "admin", f"Updated account {u['email']} (id={user_id}): {', '.join(changed) or 'noop'}", actor=actor)
        return jsonify({"ok": True, "user": {"id": u["id"], "email": u["email"], "name": u["name"]}})
    except Exception as e:
        app.logger.exception("api_admin_update_user failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/admin/users/<int:user_id>/delete", endpoint="api_admin_delete_user")
def api_admin_delete_user(user_id: int):
    denied = _require_admin()
    if denied is not None:
        return denied
    if not _use_postgres():
        return jsonify({"ok": False, "error": _t("Database not configured yet.")}), 503
    try:
        cur = _current_user()
        if cur and int(cur.get("id") or 0) == int(user_id):
            return jsonify({"ok": False, "error": _t("Cannot delete your own active session.")}), 400
        deleted = _pg.admin_delete_user(user_id)
        if not deleted:
            return jsonify({"ok": False, "error": _t("Account not found.")}), 404
        actor = _admin_actor()
        _audit_log("ADMIN", "admin", f"Deleted account {deleted['email']} (id={user_id})", actor=actor)
        return jsonify({"ok": True, "deleted_email": deleted["email"]})
    except ValueError as ve:
        return jsonify({"ok": False, "error": str(ve)}), 400
    except Exception as e:
        app.logger.exception("api_admin_delete_user failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/admin/pending/delete", endpoint="api_admin_delete_pending")
def api_admin_delete_pending():
    denied = _require_admin()
    if denied is not None:
        return denied
    if not _use_postgres():
        return jsonify({"ok": False, "error": _t("Database not configured yet.")}), 503
    data = request.get_json(silent=True) or {}
    email_val = str(data.get("email") or "").strip().lower()
    if not email_val:
        return jsonify({"ok": False, "error": _t("Invalid email.")}), 400
    try:
        ok = _pg.admin_delete_pending_registration(email_val)
        if ok:
            _audit_log("ADMIN", "admin", f"Removed pending registration: {email_val}", actor=_admin_actor())
        return jsonify({"ok": ok})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.get("/api/admin/logs", endpoint="api_admin_logs")
def api_admin_logs():
    denied = _require_admin()
    if denied is not None:
        return denied
    try:
        try:
            limit = int(request.args.get("limit") or 120)
        except Exception:
            limit = 120
        try:
            after_id = int(request.args.get("after_id") or 0) or None
        except Exception:
            after_id = None
        level = (request.args.get("level") or "").strip()
        category = (request.args.get("category") or "").strip()
        q = (request.args.get("q") or "").strip()
        logs = _admin_fetch_logs(limit=limit, after_id=after_id, level=level, category=category, search=q)
        last_id = max((int(x.get("id") or 0) for x in logs), default=(after_id or 0))
        return jsonify({"ok": True, "logs": logs, "last_id": last_id})
    except Exception as e:
        app.logger.exception("api_admin_logs failed")
        return jsonify({"ok": False, "error": str(e)}), 500


def _fmt_short_ts(iso_str: str) -> str:
    s = str(iso_str or "").strip()
    if not s:
        return "-"
    return s.replace("T", " ")[:19]


def _execute_admin_command(raw_cmd: str) -> dict:
    cmd_str = str(raw_cmd or "").strip()
    if not cmd_str:
        return {"ok": True, "lines": [], "refresh_users": False}
    try:
        parts = shlex.split(cmd_str)
    except ValueError as ve:
        return {"ok": False, "lines": [f"syntax error: {ve}"], "refresh_users": False}
    if not parts:
        return {"ok": True, "lines": [], "refresh_users": False}

    op = parts[0].lower()
    args = parts[1:]
    actor = _admin_actor()

    # Mask passwords and API keys before auditing command
    if op == "passwd" and len(args) >= 2:
        safe_cmd_for_log = f"passwd {args[0]} ***"
    elif op == "apis" and len(args) >= 3 and args[0].lower() == "add":
        safe_cmd_for_log = f"apis add {args[1]} {_mask_api_key(args[2])}"
    else:
        safe_cmd_for_log = cmd_str

    if op in ("help", "?"):
        return {
            "ok": True,
            "refresh_users": False,
            "lines": [
                "SSM Admin Terminal — available commands:",
                "  status | health                   System overview & live counters",
                "  users [query]                     List accounts (filter by email/name/id)",
                "  user <email|id>                   Inspect account details",
                "  admins                            List authorized admin emails",
                "  admin add <email>                 Authorize an admin email",
                "  admin remove <email>              Revoke an admin email (non-root)",
                "  block <email|id>                  Suspend an account immediately",
                "  unblock <email|id>                Reactivate a suspended account",
                "  passwd <email|id> <new_password>  Reset an account password (min 6 chars)",
                "  delete <email|id> --confirm       Permanently delete a non-root account",
                "  apis                              List Groq & Resend API keys and status",
                "  apis add <groq|resend> <key>      Add a managed API key",
                "  apis remove <id|key_id|masked>    Remove a DB or Env API key",
                "  apis test                         Test all active Groq API keys live",
                "  apis cooldown clear               Reset Groq in-memory cooldowns",
                "  logs [limit] [level|category]     Print recent system logs",
                "  logs clear                        Clear stored logs",
                "  pending                           List pending signups & login codes",
                "  ratelimits clear                  Clear rate-limit buckets",
                "  clear                             Clear terminal screen",
            ],
        }

    if op in ("status", "health"):
        ov = _pg.admin_get_overview() if _use_postgres() else _admin_local_overview()
        sys_info = _admin_system_info()
        return {
            "ok": True,
            "refresh_users": False,
            "lines": [
                f"env={sys_info['env']}  cloud={sys_info['cloud']}  db={'ready' if sys_info['postgres_ready'] else 'local'}  email={'ok' if sys_info['email_configured'] else 'off'}  groq_keys={sys_info['groq_keys_count']}",
                f"users={ov['total_users']}  admins={ov['total_admins']} (allowlist={ov['allowlist_count']})  blocked={ov['blocked_users']}  active_24h={ov['active_24h']}",
                f"sales={ov['total_sales']}  clients={ov['total_clients']}  ai_chats={ov['total_ai_chats']}  pending_reg={ov['pending_registrations']}  pending_login={ov['pending_logins']}",
                f"logs_24h={ov['logs_24h']}  errors_24h={ov['errors_24h']}  root_admin={sys_info['root_admin']}",
            ],
        }

    if op == "logs":
        if args and args[0].lower() == "clear":
            if _use_postgres():
                n = _pg.clear_app_logs()
            else:
                n = len(_MEM_LOGS)
                _MEM_LOGS.clear()
            _audit_log("ADMIN", "admin", f"Cleared {n} logs via terminal", actor=actor)
            return {"ok": True, "lines": [f"Cleared {n} log entries."], "refresh_users": False, "cleared_logs": True}
        limit = 30
        lvl = ""
        cat = ""
        for a in args:
            if a.isdigit():
                limit = max(1, min(int(a), 200))
            elif a.upper() in ("INFO", "WARN", "ERROR", "AUTH", "ADMIN"):
                lvl = a.upper()
            else:
                cat = a.lower()
        rows = _admin_fetch_logs(limit=limit, level=lvl, category=cat)
        if not rows:
            return {"ok": True, "lines": ["(no logs matching filter)"], "refresh_users": False}
        lines = [
            f"#{r['id']} [{_fmt_short_ts(r['created_at'])}] [{r['level']}/{r['category']}] {r['actor'] or '-'}: {r['message']}"
            for r in rows
        ]
        return {"ok": True, "lines": lines, "refresh_users": False}

    if op == "apis":
        sub = args[0].lower() if args else "list"
        if sub == "cooldown" and len(args) >= 2 and args[1].lower() == "clear":
            cleared = _ai.clear_cooldowns()
            _audit_log("ADMIN", "admin", f"Cleared Groq cooldowns via terminal ({cleared})", actor=actor)
            return {"ok": True, "lines": [f"Cleared Groq cooldowns: {cleared}"], "refresh_users": False, "refresh_apis": True}
        if sub == "add":
            if not _use_postgres():
                return {"ok": False, "lines": ["Command requires PostgreSQL cloud database."], "refresh_users": False}
            if len(args) < 3 or args[1].lower() not in ("groq", "resend"):
                return {"ok": False, "lines": ["usage: apis add <groq|resend> <api_key> [label]"], "refresh_users": False}
            prov = args[1].lower()
            raw_k = args[2].strip()
            lbl = " ".join(args[3:]).strip()
            row, created = _pg.add_managed_api_key(prov, raw_k, label=lbl, added_by=actor)
            _invalidate_api_cache()
            if not created:
                return {"ok": False, "lines": [f"Key already exists for {prov}: {_mask_api_key(raw_k)}"], "refresh_users": False}
            _audit_log("ADMIN", "admin", f"Added {prov} API key {_mask_api_key(raw_k)} via terminal", actor=actor)
            return {"ok": True, "lines": [f"Added {prov} key #{row['id']}: {_mask_api_key(raw_k)}"], "refresh_users": False, "refresh_apis": True}
        if sub in ("remove", "rm", "delete"):
            if not _use_postgres():
                return {"ok": False, "lines": ["Command requires PostgreSQL cloud database."], "refresh_users": False}
            if len(args) < 2:
                return {"ok": False, "lines": ["usage: apis remove <id|key_id|masked>"], "refresh_users": False}
            needle = args[1].strip().lower().lstrip("#")
            entries = _admin_collect_api_entries()
            hit = None
            for e in entries:
                if (e["id"] is not None and str(e["id"]) == needle) or e["key_id"].lower() == needle or needle in e["masked"].lower():
                    hit = e
                    break
            if not hit:
                return {"ok": False, "lines": [f"API key not found: {args[1]}"], "refresh_users": False}
            if hit["source"] == "env":
                _admin_remove_env_key_hash(hit["key_id"])
            else:
                _pg.delete_managed_api_key(int(hit["id"]))
            _invalidate_api_cache()
            _audit_log("ADMIN", "admin", f"Removed {hit['provider']} API key {hit['masked']} via terminal", actor=actor)
            return {"ok": True, "lines": [f"Removed {hit['provider']} key ({hit['source']}): {hit['masked']}"], "refresh_users": False, "refresh_apis": True}
        if sub == "test":
            entries = [e for e in _admin_collect_api_entries("groq", include_raw=True) if e["enabled"]]
            if not entries:
                return {"ok": True, "lines": ["(no active Groq API keys to test)"], "refresh_users": False}
            lines = [f"Testing {len(entries)} active Groq key(s):"]
            for e in entries:
                res_t = _ai.test_groq_api_key(e["_raw"])
                if e["source"] == "db" and _use_postgres():
                    with contextlib.suppress(Exception):
                        _pg.update_managed_api_key(
                            int(e["id"]),
                            last_status="ok" if res_t["ok"] else "error",
                            last_error=res_t.get("error") or f"{res_t.get('latency_ms', 0)}ms · {res_t.get('models_count', 0)} models",
                            tested=True,
                        )
                st_str = f"OK ({res_t['latency_ms']}ms, {res_t['models_count']} models)" if res_t["ok"] else f"FAIL ({res_t['error']})"
                lines.append(f"  [{e['source'].upper()}] {e['masked']:<18} {st_str}")
            _invalidate_api_cache()
            return {"ok": True, "lines": lines, "refresh_users": False, "refresh_apis": True}
        entries = _admin_collect_api_entries()
        lines = [f"Managed & Env API Keys ({len(entries)}) | default_model={_get_default_groq_model()} | email={_mailer.active_email_provider()}:"]
        if not entries:
            lines.append("  (none configured)")
        for e in entries:
            st_tag = "ON" if e["enabled"] else "OFF"
            cd = f" cooldown={e['cooldown_sec']}s" if e.get("cooldown_sec") else ""
            lt = f" last={e['last_status']}" if e.get("last_status") else ""
            lines.append(f"  [{e['provider'].upper():<6}] [{e['source'].upper():<3}] [{st_tag:<3}] {e['masked']:<18} {e['label'] or '-'}{cd}{lt}")
        return {"ok": True, "lines": lines, "refresh_users": False}

    if not _use_postgres():
        return {"ok": False, "lines": ["Command requires PostgreSQL cloud database."], "refresh_users": False}

    if op == "users":
        q = " ".join(args).strip()
        rows = _pg.admin_list_users(search=q, limit=100)
        if not rows:
            return {"ok": True, "lines": ["(no accounts found)"], "refresh_users": False}
        lines = [f"Found {len(rows)} account(s):"]
        for u in rows:
            flags = []
            if u["is_root_admin"]:
                flags.append("ROOT")
            elif u["is_admin"]:
                flags.append("ADMIN")
            if u["is_blocked"]:
                flags.append("BLOCKED")
            tag = f"[{'/'.join(flags)}]" if flags else "[USER]"
            lines.append(
                f"  #{u['id']:<4} {tag:<12} {u['email']:<34} sales={u['sales_count']:<4} clients={u['clients_count']:<4} seen={_fmt_short_ts(u['last_seen_at'])}"
            )
        return {"ok": True, "lines": lines, "refresh_users": False}

    if op == "user":
        if not args:
            return {"ok": False, "lines": ["usage: user <email|id>"], "refresh_users": False}
        u = _pg.admin_get_user_detail(args[0])
        if not u:
            return {"ok": False, "lines": [f"Account not found: {args[0]}"], "refresh_users": False}
        role = "ROOT ADMIN" if u["is_root_admin"] else ("ADMIN" if u["is_admin"] else "USER")
        status_txt = "BLOCKED" if u["is_blocked"] else "ACTIVE"
        lines = [
            f"id:       #{u['id']}",
            f"email:    {u['email']}",
            f"name:     {u['name'] or '-'}",
            f"business: {u['business_name'] or '-'}",
            f"role:     {role}  |  status: {status_txt}",
            f"data:     sales={u['sales_count']} (total={u['sales_total']:.2f}), clients={u['clients_count']}, ai_chats={u['ai_chats_count']}",
            f"created:  {_fmt_short_ts(u['created_at'])}  |  last_seen: {_fmt_short_ts(u['last_seen_at'])}",
        ]
        return {"ok": True, "lines": lines, "refresh_users": False}

    if op == "admins":
        rows = _pg.admin_list_admins()
        lines = [f"Authorized admins ({len(rows)}):"]
        for a in rows:
            tag = "ROOT" if a["is_root"] else ("ACTIVE" if a["registered"] else "PENDING")
            lines.append(f"  [{tag:<7}] {a['email']:<36} added_by={a['added_by'] or '-'}")
        return {"ok": True, "lines": lines, "refresh_users": False}

    if op == "admin":
        if len(args) < 2 or args[0].lower() not in ("add", "remove", "rm"):
            return {"ok": False, "lines": ["usage: admin add <email> | admin remove <email>"], "refresh_users": False}
        sub = args[0].lower()
        target_email = args[1].strip().lower()
        if not _EMAIL_RE.match(target_email):
            return {"ok": False, "lines": [f"Invalid email: {target_email}"], "refresh_users": False}
        if sub == "add":
            _pg.admin_add_admin(target_email, actor)
            _audit_log("ADMIN", "admin", f"terminal: {safe_cmd_for_log}", actor=actor)
            return {"ok": True, "lines": [f"Authorized admin: {target_email}"], "refresh_users": True}
        if _pg.is_root_admin(target_email):
            return {"ok": False, "lines": ["Cannot remove primary root admin."], "refresh_users": False}
        ok = _pg.admin_remove_admin(target_email)
        if not ok:
            return {"ok": False, "lines": [f"Admin not found: {target_email}"], "refresh_users": False}
        _audit_log("ADMIN", "admin", f"terminal: {safe_cmd_for_log}", actor=actor)
        return {"ok": True, "lines": [f"Revoked admin: {target_email}"], "refresh_users": True}

    if op in ("block", "unblock"):
        if not args:
            return {"ok": False, "lines": [f"usage: {op} <email|id>"], "refresh_users": False}
        u = _pg.admin_get_user_detail(args[0])
        if not u:
            return {"ok": False, "lines": [f"Account not found: {args[0]}"], "refresh_users": False}
        if u["is_root_admin"]:
            return {"ok": False, "lines": ["Cannot block the primary root admin."], "refresh_users": False}
        _pg.admin_set_blocked(u["id"], op == "block")
        _audit_log("ADMIN", "admin", f"terminal: {safe_cmd_for_log}", actor=actor)
        verb = "Suspended" if op == "block" else "Reactivated"
        return {"ok": True, "lines": [f"{verb}: {u['email']} (#{u['id']})"], "refresh_users": True}

    if op == "passwd":
        if len(args) < 2:
            return {"ok": False, "lines": ["usage: passwd <email|id> <new_password>"], "refresh_users": False}
        u = _pg.admin_get_user_detail(args[0])
        if not u:
            return {"ok": False, "lines": [f"Account not found: {args[0]}"], "refresh_users": False}
        if len(args[1]) < 6:
            return {"ok": False, "lines": ["Password must be at least 6 characters."], "refresh_users": False}
        _pg.admin_update_user(u["id"], password_hash=generate_password_hash(args[1]))
        _audit_log("ADMIN", "admin", f"terminal: {safe_cmd_for_log}", actor=actor)
        return {"ok": True, "lines": [f"Password updated for {u['email']} (#{u['id']})."], "refresh_users": False}

    if op == "delete":
        if not args:
            return {"ok": False, "lines": ["usage: delete <email|id> --confirm"], "refresh_users": False}
        u = _pg.admin_get_user_detail(args[0])
        if not u:
            return {"ok": False, "lines": [f"Account not found: {args[0]}"], "refresh_users": False}
        if u["is_root_admin"]:
            return {"ok": False, "lines": ["Cannot delete the primary root admin."], "refresh_users": False}
        cur = _current_user()
        if cur and int(cur.get("id") or 0) == int(u["id"]):
            return {"ok": False, "lines": ["Cannot delete your own active session."], "refresh_users": False}
        if "--confirm" not in args:
            return {
                "ok": False,
                "lines": [f"Refused without --confirm. Run: delete {u['email']} --confirm"],
                "refresh_users": False,
            }
        _pg.admin_delete_user(u["id"])
        _audit_log("ADMIN", "admin", f"terminal: {safe_cmd_for_log}", actor=actor)
        return {"ok": True, "lines": [f"Deleted account: {u['email']} (#{u['id']}) and all associated data."], "refresh_users": True}

    if op == "pending":
        if len(args) >= 2 and args[0].lower() == "clear":
            ok = _pg.admin_delete_pending_registration(args[1])
            if ok:
                _audit_log("ADMIN", "admin", f"terminal: {safe_cmd_for_log}", actor=actor)
            return {"ok": ok, "lines": [f"Removed pending signup: {args[1]}" if ok else f"Not found: {args[1]}"], "refresh_users": ok}
        p = _pg.admin_list_pending()
        lines = [f"Pending registrations ({len(p['registrations'])}):"]
        for r in p["registrations"]:
            st = "EXPIRED" if r["expired"] else "ACTIVE"
            lines.append(f"  [{st}] {r['email']} (attempts={r['attempts']}, created={_fmt_short_ts(r['created_at'])})")
        lines.append(f"Pending logins ({len(p['logins'])}):")
        for l in p["logins"]:
            st = "EXPIRED" if l["expired"] else "ACTIVE"
            lines.append(f"  [{st}] {l['email']} (user=#{l['user_id']}, attempts={l['attempts']})")
        return {"ok": True, "lines": lines, "refresh_users": False}

    if op == "ratelimits" and args and args[0].lower() == "clear":
        n = _pg.admin_clear_rate_limits()
        _audit_log("ADMIN", "admin", f"Cleared {n} rate-limit buckets via terminal", actor=actor)
        return {"ok": True, "lines": [f"Cleared {n} rate-limit bucket(s)."], "refresh_users": False}

    return {"ok": False, "lines": [f"Unknown command: {op}. Type 'help' for available commands."], "refresh_users": False}


@app.post("/api/admin/terminal", endpoint="api_admin_terminal")
def api_admin_terminal():
    denied = _require_admin()
    if denied is not None:
        return denied
    data = request.get_json(silent=True) or {}
    raw_cmd = str(data.get("command") or "").strip()
    if len(raw_cmd) > 400:
        return jsonify({"ok": False, "lines": ["Command too long."]}), 400
    try:
        res = _execute_admin_command(raw_cmd)
        return jsonify(res)
    except Exception as e:
        app.logger.exception("api_admin_terminal failed")
        return jsonify({"ok": False, "lines": [f"error: {e}"]}), 500


# --------------------------------------------------------------------------------------
# Admin API Key Management (/api/admin/apis/*)
# --------------------------------------------------------------------------------------
_SUPPORTED_API_PROVIDERS = ("groq", "resend")


def _admin_remove_env_key_hash(kid: str) -> None:
    raw_rem = _pg.get_system_config("removed_env_key_hashes", [])
    rem_set = {str(x).strip() for x in (raw_rem if isinstance(raw_rem, list) else []) if str(x).strip()}
    rem_set.add(kid)
    _pg.set_system_config("removed_env_key_hashes", sorted(rem_set))
    raw_dis = _pg.get_system_config("disabled_env_key_hashes", [])
    dis_set = {str(x).strip() for x in (raw_dis if isinstance(raw_dis, list) else []) if str(x).strip()}
    if kid in dis_set:
        dis_set.remove(kid)
        _pg.set_system_config("disabled_env_key_hashes", sorted(dis_set))


def _admin_unremove_env_key_hashes(kids: set[str]) -> None:
    if not kids or not _use_postgres():
        return
    raw_rem = _pg.get_system_config("removed_env_key_hashes", [])
    rem_set = {str(x).strip() for x in (raw_rem if isinstance(raw_rem, list) else []) if str(x).strip()}
    if rem_set & kids:
        rem_set -= kids
        _pg.set_system_config("removed_env_key_hashes", sorted(rem_set))


def _admin_collect_api_entries(provider_filter: str = "", *, include_raw: bool = False) -> list[dict]:
    prov_f = (provider_filter or "").strip().lower()
    st_pool = _load_api_pool_state(force=True)
    db_rows = st_pool.get("rows") or []
    disabled_env = st_pool.get("disabled_env") or set()
    removed_env = st_pool.get("removed_env") or set()

    entries: list[dict] = []
    seen_hashes: set[tuple[str, str]] = set()

    for r in db_rows:
        prov = str(r.get("provider") or "groq").strip().lower()
        if prov_f and prov != prov_f:
            continue
        raw = str(r.get("api_key") or "").strip()
        if not raw:
            continue
        kid = _ai._key_id(raw)
        seen_hashes.add((prov, kid))
        item = {
            "id": int(r["id"]),
            "key_id": kid,
            "provider": prov,
            "source": "db",
            "label": str(r.get("label") or ""),
            "masked": _mask_api_key(raw),
            "enabled": bool(r.get("enabled")),
            "priority": int(r.get("priority") or 100),
            "last_status": str(r.get("last_status") or ""),
            "last_error": str(r.get("last_error") or ""),
            "last_tested_at": str(r.get("last_tested_at") or ""),
            "added_by": str(r.get("added_by") or ""),
            "created_at": str(r.get("created_at") or ""),
            "cooldown_sec": _ai.get_key_cooldown_seconds(raw) if prov == "groq" else 0,
        }
        if include_raw:
            item["_raw"] = raw
        entries.append(item)

    if not prov_f or prov_f == "groq":
        env_groq = _ai.parse_groq_api_keys(
            os.environ.get("GROQ_API_KEY") or "",
            os.environ.get("GROQ_API_KEYS") or "",
        )
        for idx, raw in enumerate(env_groq, start=1):
            kid = _ai._key_id(raw)
            if kid in removed_env or ("groq", kid) in seen_hashes:
                continue
            seen_hashes.add(("groq", kid))
            item = {
                "id": None,
                "key_id": kid,
                "provider": "groq",
                "source": "env",
                "label": f"Env #{idx}",
                "masked": _mask_api_key(raw),
                "enabled": kid not in disabled_env,
                "priority": 500 + idx,
                "last_status": "",
                "last_error": "",
                "last_tested_at": "",
                "added_by": "env",
                "created_at": "",
                "cooldown_sec": _ai.get_key_cooldown_seconds(raw),
            }
            if include_raw:
                item["_raw"] = raw
            entries.append(item)

    if not prov_f or prov_f == "resend":
        env_resend = (os.environ.get("RESEND_API_KEY") or "").strip()
        if env_resend:
            kid = _ai._key_id(env_resend)
            if kid not in removed_env and ("resend", kid) not in seen_hashes:
                seen_hashes.add(("resend", kid))
                item = {
                    "id": None,
                    "key_id": kid,
                    "provider": "resend",
                    "source": "env",
                    "label": "Env Resend",
                    "masked": _mask_api_key(env_resend),
                    "enabled": kid not in disabled_env,
                    "priority": 500,
                    "last_status": "",
                    "last_error": "",
                    "last_tested_at": "",
                    "added_by": "env",
                    "created_at": "",
                    "cooldown_sec": 0,
                }
                if include_raw:
                    item["_raw"] = env_resend
                entries.append(item)

    return entries


@app.get("/api/admin/apis", endpoint="api_admin_list_apis")
def api_admin_list_apis():
    denied = _require_admin()
    if denied is not None:
        return denied
    try:
        prov = (request.args.get("provider") or "").strip().lower()
        entries = _admin_collect_api_entries(prov)
        all_entries = entries if not prov else _admin_collect_api_entries()
        groq_all = [e for e in all_entries if e["provider"] == "groq"]
        groq_on = [e for e in groq_all if e["enabled"]]
        resend_all = [e for e in all_entries if e["provider"] == "resend"]
        resend_on = [e for e in resend_all if e["enabled"]]
        return jsonify({
            "ok": True,
            "keys": entries,
            "summary": {
                "groq_total": len(groq_all),
                "groq_active": len(groq_on),
                "resend_total": len(resend_all),
                "resend_active": len(resend_on),
                "email_provider": _mailer.active_email_provider(),
                "default_groq_model": _get_default_groq_model(),
                "allowed_models": [{"id": m[0], "label": m[1]} for m in _ai.ALLOWED_MODELS],
            },
        })
    except Exception as e:
        app.logger.exception("api_admin_list_apis failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/admin/apis", endpoint="api_admin_add_apis")
def api_admin_add_apis():
    denied = _require_admin()
    if denied is not None:
        return denied
    if not _use_postgres():
        return jsonify({"ok": False, "error": _t("Database not configured yet.")}), 503
    data = request.get_json(silent=True) or {}
    prov = str(data.get("provider") or "groq").strip().lower()
    if prov not in _SUPPORTED_API_PROVIDERS:
        return jsonify({"ok": False, "error": _t("Unsupported API provider.")}), 400
    raw_blob = str(data.get("keys") or data.get("api_key") or "").strip()
    label = str(data.get("label") or "").strip()[:80]
    parsed = _ai.parse_groq_api_keys(raw_blob)
    if not parsed:
        return jsonify({"ok": False, "error": _t("Please paste at least one valid API key.")}), 400
    try:
        actor = _admin_actor()
        added_cnt = 0
        skipped_cnt = 0
        re_enabled_kids: set[str] = set()
        for idx, k in enumerate(parsed[:50], start=1):
            if len(k) < 10:
                skipped_cnt += 1
                continue
            re_enabled_kids.add(_ai._key_id(k))
            item_label = label if (label and len(parsed) == 1) else (f"{label} #{idx}" if label else "")
            _row, created = _pg.add_managed_api_key(prov, k, label=item_label, added_by=actor)
            if created:
                added_cnt += 1
            else:
                skipped_cnt += 1
        _admin_unremove_env_key_hashes(re_enabled_kids)
        _invalidate_api_cache()
        if added_cnt > 0:
            _audit_log("ADMIN", "admin", f"Added {added_cnt} {prov} API key(s) (skipped={skipped_cnt})", actor=actor)
        return jsonify({"ok": True, "added": added_cnt, "skipped": skipped_cnt})
    except Exception as e:
        app.logger.exception("api_admin_add_apis failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/admin/apis/toggle", endpoint="api_admin_toggle_api")
def api_admin_toggle_api():
    denied = _require_admin()
    if denied is not None:
        return denied
    if not _use_postgres():
        return jsonify({"ok": False, "error": _t("Database not configured yet.")}), 503
    data = request.get_json(silent=True) or {}
    source = str(data.get("source") or "db").strip().lower()
    actor = _admin_actor()
    try:
        if source == "env":
            kid = str(data.get("key_id") or "").strip()
            if not kid:
                return jsonify({"ok": False, "error": _t("Key not found.")}), 400
            raw_dis = _pg.get_system_config("disabled_env_key_hashes", [])
            dis_set = {str(x).strip() for x in (raw_dis if isinstance(raw_dis, list) else []) if str(x).strip()}
            if kid in dis_set:
                dis_set.remove(kid)
                new_enabled = True
            else:
                dis_set.add(kid)
                new_enabled = False
            _pg.set_system_config("disabled_env_key_hashes", sorted(dis_set))
            _invalidate_api_cache()
            _audit_log("ADMIN", "admin", f"{'Enabled' if new_enabled else 'Paused'} env API key ({kid})", actor=actor)
            return jsonify({"ok": True, "enabled": new_enabled})

        key_db_id = int(data.get("id") or 0)
        row = _pg.get_managed_api_key(key_db_id)
        if not row:
            return jsonify({"ok": False, "error": _t("Key not found.")}), 404
        new_enabled = not bool(row.get("enabled"))
        _pg.update_managed_api_key(key_db_id, enabled=new_enabled)
        _invalidate_api_cache()
        _audit_log(
            "ADMIN",
            "admin",
            f"{'Enabled' if new_enabled else 'Paused'} {row['provider']} API key {_mask_api_key(row['api_key'])}",
            actor=actor,
        )
        return jsonify({"ok": True, "enabled": new_enabled})
    except Exception as e:
        app.logger.exception("api_admin_toggle_api failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/admin/apis/delete", endpoint="api_admin_delete_api")
def api_admin_delete_api():
    denied = _require_admin()
    if denied is not None:
        return denied
    if not _use_postgres():
        return jsonify({"ok": False, "error": _t("Database not configured yet.")}), 503
    data = request.get_json(silent=True) or {}
    source = str(data.get("source") or "db").strip().lower()
    actor = _admin_actor()
    try:
        if source == "env":
            kid = str(data.get("key_id") or "").strip()
            if not kid:
                return jsonify({"ok": False, "error": _t("Key not found.")}), 400
            _admin_remove_env_key_hash(kid)
            _invalidate_api_cache()
            _audit_log("ADMIN", "admin", f"Removed env API key ({kid})", actor=actor)
            return jsonify({"ok": True})

        key_db_id = int(data.get("id") or 0)
        deleted = _pg.delete_managed_api_key(key_db_id)
        if not deleted:
            return jsonify({"ok": False, "error": _t("Key not found.")}), 404
        _invalidate_api_cache()
        _audit_log(
            "ADMIN",
            "admin",
            f"Deleted {deleted['provider']} API key {_mask_api_key(deleted['api_key'])}",
            actor=actor,
        )
        return jsonify({"ok": True})
    except Exception as e:
        app.logger.exception("api_admin_delete_api failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/admin/apis/test", endpoint="api_admin_test_api")
def api_admin_test_api():
    denied = _require_admin()
    if denied is not None:
        return denied
    data = request.get_json(silent=True) or {}
    test_all = bool(data.get("all"))
    prov_filter = str(data.get("provider") or "").strip().lower()
    target_id = data.get("id")
    target_kid = str(data.get("key_id") or "").strip()

    entries = _admin_collect_api_entries(prov_filter, include_raw=True)
    targets: list[dict] = []
    if test_all:
        targets = [e for e in entries if e["enabled"]]
    else:
        for e in entries:
            if target_id is not None and e["id"] is not None and int(e["id"]) == int(target_id):
                targets = [e]
                break
            if target_kid and e["key_id"] == target_kid:
                targets = [e]
                break

    if not targets:
        return jsonify({"ok": False, "error": _t("Key not found.")}), 404

    results = []
    for e in targets[:25]:
        if e["provider"] == "resend":
            res_t = _mailer.test_resend_api_key(e["_raw"])
            summary = f"{res_t.get('latency_ms', 0)}ms" if res_t["ok"] else str(res_t.get("error") or "Error")
        else:
            res_t = _ai.test_groq_api_key(e["_raw"])
            summary = (
                f"{res_t.get('latency_ms', 0)}ms · {res_t.get('models_count', 0)} models"
                if res_t["ok"]
                else str(res_t.get("error") or "Error")
            )
        if e["source"] == "db" and _use_postgres() and e["id"] is not None:
            with contextlib.suppress(Exception):
                _pg.update_managed_api_key(
                    int(e["id"]),
                    last_status="ok" if res_t["ok"] else "error",
                    last_error=summary[:240],
                    tested=True,
                )
        results.append({
            "id": e["id"],
            "key_id": e["key_id"],
            "provider": e["provider"],
            "masked": e["masked"],
            "ok": bool(res_t["ok"]),
            "latency_ms": int(res_t.get("latency_ms") or 0),
            "detail": summary,
        })

    _invalidate_api_cache()
    ok_cnt = sum(1 for r in results if r["ok"])
    _audit_log("ADMIN", "admin", f"Tested {len(results)} API key(s): {ok_cnt} ok, {len(results) - ok_cnt} failed", actor=_admin_actor())
    return jsonify({"ok": True, "results": results, "ok_count": ok_cnt, "total": len(results)})


@app.post("/api/admin/apis/cooldown/clear", endpoint="api_admin_clear_cooldowns")
def api_admin_clear_cooldowns():
    denied = _require_admin()
    if denied is not None:
        return denied
    cleared = _ai.clear_cooldowns()
    _audit_log("ADMIN", "admin", f"Cleared Groq cooldowns ({cleared})", actor=_admin_actor())
    return jsonify({"ok": True, "cleared": cleared})


@app.post("/api/admin/apis/config", endpoint="api_admin_api_config")
def api_admin_api_config():
    denied = _require_admin()
    if denied is not None:
        return denied
    if not _use_postgres():
        return jsonify({"ok": False, "error": _t("Database not configured yet.")}), 503
    data = request.get_json(silent=True) or {}
    model = str(data.get("default_groq_model") or "").strip()[:120]
    allowed_ids = {m[0] for m in _ai.ALLOWED_MODELS}
    if model and model not in allowed_ids:
        return jsonify({"ok": False, "error": _t("Invalid model.")}), 400
    try:
        _pg.set_system_config("default_groq_model", {"model": model})
        _invalidate_api_cache()
        _audit_log("ADMIN", "admin", f"Updated default Groq model: {model or _ai.DEFAULT_GROQ_MODEL}", actor=_admin_actor())
        return jsonify({"ok": True, "default_groq_model": _get_default_groq_model()})
    except Exception as e:
        app.logger.exception("api_admin_api_config failed")
        return jsonify({"ok": False, "error": str(e)}), 500
