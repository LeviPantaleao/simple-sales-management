"""mailer.py — Zero-dependency email sender for SSM (supports Resend API and SMTP).

Provider selection order:
  1) Resend API: set RESEND_API_KEY (and optionally MAIL_FROM)
  2) SMTP:       set SMTP_HOST, SMTP_USER, SMTP_PASS (and optionally SMTP_PORT, SMTP_FROM, SMTP_SSL)
"""
from __future__ import annotations

import html
import json
import os
import smtplib
import ssl
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from typing import Callable

_RESEND_KEY_RESOLVER: Callable[[], str] | None = None


def set_resend_key_resolver(fn: Callable[[], str] | None) -> None:
    global _RESEND_KEY_RESOLVER
    _RESEND_KEY_RESOLVER = fn


def _resend_api_key() -> str:
    if _RESEND_KEY_RESOLVER is not None:
        try:
            resolved = (_RESEND_KEY_RESOLVER() or "").strip()
            if resolved:
                return resolved
        except Exception:
            pass
    return (os.environ.get("RESEND_API_KEY") or "").strip()


def active_email_provider() -> str:
    if _resend_api_key():
        return "resend"
    s = _smtp_config()
    if s["host"] and s["user"] and s["pass"]:
        return "smtp"
    return "none"


def test_resend_api_key(api_key: str, timeout: float = 6.0) -> dict:
    """Verify a Resend API key via read-only GET /domains (sends zero emails)."""
    key = (api_key or "").strip()
    if not key:
        return {"ok": False, "status": 0, "latency_ms": 0, "error": "Empty API key"}
    t0 = time.perf_counter()
    req = urllib.request.Request(
        "https://api.resend.com/domains",
        method="GET",
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "User-Agent": "SSM-Mailer/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ms = int((time.perf_counter() - t0) * 1000)
            return {"ok": 200 <= resp.status < 300, "status": int(resp.status), "latency_ms": ms, "error": ""}
    except urllib.error.HTTPError as e:
        ms = int((time.perf_counter() - t0) * 1000)
        detail = ""
        try:
            raw = e.read().decode("utf-8", errors="ignore")
            obj = json.loads(raw)
            detail = str(obj.get("message") or raw)[:180]
        except Exception:
            detail = str(e.reason or "")[:180]
        # Note: Resend "sending-only" restricted keys return 401/403 on /domains with a specific message; report clearly
        return {"ok": False, "status": int(e.code), "latency_ms": ms, "error": f"HTTP {e.code}: {detail}".strip()}
    except Exception as e:
        ms = int((time.perf_counter() - t0) * 1000)
        return {"ok": False, "status": 0, "latency_ms": ms, "error": str(e)[:180]}


def _smtp_config() -> dict:
    host = (os.environ.get("SMTP_HOST") or "").strip()
    user = (os.environ.get("SMTP_USER") or "").strip()
    pwd = (os.environ.get("SMTP_PASS") or "").strip()
    try:
        port = int((os.environ.get("SMTP_PORT") or "587").strip())
    except Exception:
        port = 587
    from_addr = (os.environ.get("SMTP_FROM") or os.environ.get("MAIL_FROM") or user).strip()
    use_ssl_raw = (os.environ.get("SMTP_SSL") or "").strip().lower()
    use_ssl = (use_ssl_raw in ("1", "true", "yes")) or (port == 465 and use_ssl_raw not in ("0", "false", "no"))
    return {
        "host": host,
        "port": port,
        "user": user,
        "pass": pwd,
        "from": from_addr,
        "ssl": use_ssl,
    }


def is_email_configured() -> bool:
    if _resend_api_key():
        return True
    s = _smtp_config()
    return bool(s["host"] and s["user"] and s["pass"])


def _send_via_resend(to_email: str, subject: str, text_body: str, html_body: str) -> tuple[bool, str | None]:
    api_key = _resend_api_key()
    from_addr = (
        os.environ.get("MAIL_FROM")
        or os.environ.get("RESEND_FROM")
        or "Simple Sales Management <onboarding@resend.dev>"
    ).strip()
    payload = {
        "from": from_addr,
        "to": [to_email],
        "subject": subject,
        "text": text_body,
        "html": html_body,
    }
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "SSM-Mailer/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if 200 <= resp.status < 300:
                return True, None
            return False, f"Resend HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", errors="ignore")[:240]
        except Exception:
            pass
        return False, f"Resend error ({e.code}): {detail or e.reason}"
    except Exception as e:
        return False, f"Resend connection error: {e}"


def _send_via_smtp(to_email: str, subject: str, text_body: str, html_body: str) -> tuple[bool, str | None]:
    cfg = _smtp_config()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["from"] or cfg["user"]
    msg["To"] = to_email
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    ctx = ssl.create_default_context()
    try:
        if cfg["ssl"]:
            with smtplib.SMTP_SSL(cfg["host"], cfg["port"], context=ctx, timeout=15) as server:
                server.login(cfg["user"], cfg["pass"])
                server.send_message(msg)
        else:
            with smtplib.SMTP(cfg["host"], cfg["port"], timeout=15) as server:
                server.ehlo()
                server.starttls(context=ctx)
                server.ehlo()
                server.login(cfg["user"], cfg["pass"])
                server.send_message(msg)
        return True, None
    except Exception as e:
        return False, f"SMTP error: {e}"


def send_verification_code(
    to_email: str,
    code: str,
    *,
    user_name: str = "",
    t_fn: Callable[[str], str] | None = None,
    purpose: str = "register",
) -> tuple[bool, str | None]:
    """Send a 6-digit registration or login verification code via Resend or SMTP."""
    _ = t_fn or (lambda s: s)
    app_title = "Simple Sales Management"
    subject = f"{code} — {app_title}"
    greeting = f"{_('Hello')}{(', ' + user_name) if user_name else ''},"
    if purpose == "login":
        intro = _("Use the verification code below to sign in to your account:")
        expiry = _("This code expires in 15 minutes. If you did not try to sign in, you can safely ignore this email.")
    else:
        intro = _("Use the verification code below to complete your registration:")
        expiry = _("This code expires in 15 minutes. If you did not request this, you can safely ignore this email.")

    text_body = f"{greeting}\n\n{intro}\n\n{code}\n\n{expiry}\n\n— {app_title}\n"
    html_body = (
        '<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Arial,sans-serif;'
        'max-width:480px;margin:0 auto;padding:24px;background:#1b1c1e;color:#dadbdd;'
        'border-radius:10px;border:1px solid #313235;">'
        f'<h2 style="margin:0 0 12px;font-size:20px;color:#f2f1ed;">{html.escape(app_title)}</h2>'
        f'<p style="margin:0 0 12px;line-height:1.5;">{html.escape(greeting)}</p>'
        f'<p style="margin:0 0 18px;line-height:1.5;color:#c0c2c6;">{html.escape(intro)}</p>'
        '<div style="text-align:center;padding:16px;margin:0 0 18px;background:#242527;'
        'border:1px solid #39a55a;border-radius:8px;font-size:32px;font-weight:900;'
        f'letter-spacing:8px;color:#f2f1ed;">{html.escape(code)}</div>'
        f'<p style="margin:0;font-size:13px;color:#96979b;line-height:1.5;">{html.escape(expiry)}</p>'
        "</div>"
    )

    if _resend_api_key():
        return _send_via_resend(to_email, subject, text_body, html_body)

    cfg = _smtp_config()
    if cfg["host"] and cfg["user"] and cfg["pass"]:
        return _send_via_smtp(to_email, subject, text_body, html_body)

    return False, _("Email delivery is not configured yet.")


def send_login_code(
    to_email: str,
    code: str,
    *,
    user_name: str = "",
    t_fn: Callable[[str], str] | None = None,
) -> tuple[bool, str | None]:
    """Send a 6-digit login verification code via Resend or SMTP."""
    return send_verification_code(to_email, code, user_name=user_name, t_fn=t_fn, purpose="login")
