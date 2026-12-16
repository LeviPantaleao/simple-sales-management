"""scripts/translate_catalogs.py — Open-source GNU gettext / Babel translation workflow.

Extracts English source strings from server.py, ai_assistant.py, mailer.py,
captcha.py, and viewables/*.html into translations/messages.pot, updates locale
.po catalogs, optionally translates missing entries via LibreTranslate
(open-source MT engine), and compiles .mo files for Flask-Babel.

Usage:
  python scripts/translate_catalogs.py extract
  python scripts/translate_catalogs.py update
  python scripts/translate_catalogs.py translate --url http://127.0.0.1:5001
  python scripts/translate_catalogs.py compile
  python scripts/translate_catalogs.py all
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po, write_po

ROOT = Path(__file__).resolve().parent.parent
TRANSLATIONS_DIR = ROOT / "translations"
POT_FILE = TRANSLATIONS_DIR / "messages.pot"
BABEL_CFG = ROOT / "babel.cfg"

# Supported target locales (English 'en' is the original source language).
TARGET_LOCALES = {
    "pt_BR": "pt",
    "es": "es",
    "fr": "fr",
    "de": "de",
    "it": "it",
}


def _pybabel_cmd() -> list[str]:
    return [sys.executable, "-m", "babel.messages.frontend"]


def cmd_extract() -> None:
    TRANSLATIONS_DIR.mkdir(parents=True, exist_ok=True)
    cmd = _pybabel_cmd() + [
        "extract",
        "-F", str(BABEL_CFG),
        "-k", "_",
        "-k", "_t",
        "-k", "lang_t",
        "-k", "tr",
        "-o", str(POT_FILE),
        str(ROOT),
    ]
    subprocess.run(cmd, check=True)
    print(f"[i18n] Extracted template: {POT_FILE}")


def cmd_update(locales: list[str] | None = None) -> None:
    if not POT_FILE.exists():
        cmd_extract()
    for loc in (locales or list(TARGET_LOCALES.keys())):
        po_path = TRANSLATIONS_DIR / loc / "LC_MESSAGES" / "messages.po"
        if po_path.exists():
            cmd = _pybabel_cmd() + [
                "update",
                "-i", str(POT_FILE),
                "-d", str(TRANSLATIONS_DIR),
                "-l", loc,
            ]
        else:
            cmd = _pybabel_cmd() + [
                "init",
                "-i", str(POT_FILE),
                "-d", str(TRANSLATIONS_DIR),
                "-l", loc,
            ]
        subprocess.run(cmd, check=True)
        print(f"[i18n] Updated catalog: {po_path}")


def _libretranslate(text: str, target_lang: str, base_url: str, api_key: str = "") -> str:
    url = base_url.rstrip("/") + "/translate"
    payload = {
        "q": text,
        "source": "en",
        "target": target_lang,
        "format": "text",
    }
    if api_key:
        payload["api_key"] = api_key
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return str(data.get("translatedText") or text)


def cmd_translate(base_url: str, api_key: str = "", locales: list[str] | None = None) -> None:
    for loc in (locales or list(TARGET_LOCALES.keys())):
        target_code = TARGET_LOCALES.get(loc, loc.split("_")[0].lower())
        po_path = TRANSLATIONS_DIR / loc / "LC_MESSAGES" / "messages.po"
        if not po_path.exists():
            cmd_update([loc])
        with po_path.open("rb") as f:
            catalog = read_po(f, locale=loc)

        translated = 0
        for msg in catalog:
            if not msg.id or msg.string:
                continue
            try:
                msg.string = _libretranslate(str(msg.id), target_code, base_url, api_key)
                translated += 1
            except (urllib.error.URLError, TimeoutError, Exception) as e:
                print(f"[i18n] LibreTranslate error ({loc}, {msg.id!r}): {e}", file=sys.stderr)
                break

        with po_path.open("wb") as f:
            write_po(f, catalog)
        print(f"[i18n] Translated {translated} missing entries for {loc}")


def cmd_compile(locales: list[str] | None = None) -> None:
    for loc in (locales or list(TARGET_LOCALES.keys())):
        po_path = TRANSLATIONS_DIR / loc / "LC_MESSAGES" / "messages.po"
        mo_path = TRANSLATIONS_DIR / loc / "LC_MESSAGES" / "messages.mo"
        if not po_path.exists():
            continue
        with po_path.open("rb") as f:
            catalog = read_po(f, locale=loc)
        with mo_path.open("wb") as f:
            write_mo(f, catalog)
        print(f"[i18n] Compiled binary catalog: {mo_path}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Open-source GNU gettext / Babel translation helper for SSM")
    parser.add_argument("action", choices=["extract", "update", "translate", "compile", "all"])
    parser.add_argument("--locale", action="append", help="Specific locale(s) to process")
    parser.add_argument(
        "--url",
        default=os.environ.get("LIBRETRANSLATE_URL", "http://127.0.0.1:5001"),
        help="LibreTranslate server URL (default: $LIBRETRANSLATE_URL or http://127.0.0.1:5001)",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("LIBRETRANSLATE_API_KEY", ""),
        help="Optional LibreTranslate API key",
    )
    args = parser.parse_args()

    if args.action == "extract":
        cmd_extract()
    elif args.action == "update":
        cmd_update(args.locale)
    elif args.action == "translate":
        cmd_translate(args.url, args.api_key, args.locale)
    elif args.action == "compile":
        cmd_compile(args.locale)
    elif args.action == "all":
        cmd_extract()
        cmd_update(args.locale)
        if os.environ.get("LIBRETRANSLATE_URL"):
            cmd_translate(args.url, args.api_key, args.locale)
        cmd_compile(args.locale)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
