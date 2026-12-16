"""languages.py — Open-source GNU gettext / Babel translation loader for SSM.

English ('en') is the original source language.
All other supported languages are loaded from standard GNU gettext binary
catalogs compiled by Babel (`translations/<locale>/LC_MESSAGES/messages.mo`).
"""
from __future__ import annotations

import contextlib
import locale as _py_locale
import os
import re
import threading
from pathlib import Path

from babel.support import Translations

SUPPORTED_LOCALES: list[tuple[str, str]] = [
    ("en", "English"),
    ("pt_BR", "Português (Brasil)"),
    ("es", "Español"),
    ("fr", "Français"),
    ("de", "Deutsch"),
    ("it", "Italiano"),
]

_BASE_TO_LOCALE: dict[str, str] = {
    "en": "en",
    "pt": "pt_BR",
    "es": "es",
    "fr": "fr",
    "de": "de",
    "it": "it",
}

_LANG_WORD_TO_CODE: dict[str, str] = {
    "english": "en",
    "portuguese": "pt",
    "portugues": "pt",
    "português": "pt",
    "spanish": "es",
    "espanol": "es",
    "español": "es",
    "french": "fr",
    "francais": "fr",
    "français": "fr",
    "german": "de",
    "deutsch": "de",
    "italian": "it",
    "italiano": "it",
}

TRANSLATIONS_DIR = Path(__file__).resolve().parent / "translations"

_CATALOG_LOCK = threading.Lock()
_CATALOG_CACHE: dict[str, Translations] = {}


def is_rtl(locale_str: str | None = None) -> bool:
    return False


def canon_locale(tag: str | None) -> str:
    """Normalize any locale tag (BCP-47, POSIX, or Windows full name) to one of
    SSM's supported catalog codes ('en', 'pt_BR', 'es', 'fr', 'de', 'it') or 'auto'.
    """
    if not tag:
        return "en"
    s = str(tag).strip()
    if not s:
        return "en"
    if s.lower() == "auto":
        return "auto"

    s = s.split(":", 1)[0].split(".", 1)[0].split("@", 1)[0]
    s = s.replace("-", "_").replace(" ", "_")
    toks = [re.sub(r"[^A-Za-z]", "", x) for x in s.split("_") if x]
    toks = [tok for tok in toks if tok]
    if not toks:
        return "en"

    first = toks[0].lower()
    base = _LANG_WORD_TO_CODE.get(first) or (first[:2] if len(first) >= 2 else "en")
    return _BASE_TO_LOCALE.get(base, "en")


_COUNTRY_TO_LOCALE: dict[str, str] = {
    "BR": "pt_BR", "PT": "pt_BR", "AO": "pt_BR", "MZ": "pt_BR",
    "CV": "pt_BR", "GW": "pt_BR", "ST": "pt_BR", "TL": "pt_BR",
    "ES": "es", "MX": "es", "AR": "es", "CO": "es", "CL": "es",
    "PE": "es", "VE": "es", "EC": "es", "GT": "es", "CU": "es",
    "BO": "es", "DO": "es", "HN": "es", "PY": "es", "SV": "es",
    "NI": "es", "CR": "es", "PA": "es", "UY": "es", "PR": "es",
    "FR": "fr", "MC": "fr",
    "DE": "de", "AT": "de", "LI": "de",
    "IT": "it", "SM": "it", "VA": "it",
}


def country_to_locale(country_code: str | None) -> str | None:
    if not country_code:
        return None
    return _COUNTRY_TO_LOCALE.get(str(country_code).strip().upper())


def match_accept_language(header_value: str | None, country_code: str | None = None) -> str:
    """Parse an HTTP Accept-Language header (with q-weights) and return the
    highest-priority supported locale, falling back to 'en'.

    If the browser sends English first (common when Chrome UI is in English on a
    non-English OS), a matching secondary Accept-Language entry or country hint
    (e.g. Vercel's X-Vercel-IP-Country) is used until the user manually picks a language.
    """
    ranked: list[tuple[float, int, str]] = []
    if header_value:
        for idx, part in enumerate(str(header_value).split(",")):
            part = part.strip()
            if not part:
                continue
            pieces = [p.strip() for p in part.split(";")]
            lang_tag = pieces[0]
            if not lang_tag or lang_tag == "*":
                continue
            q = 1.0
            for p in pieces[1:]:
                if p.lower().startswith("q="):
                    try:
                        q = float(p[2:].strip())
                    except Exception:
                        q = 1.0
            ranked.append((q, -idx, lang_tag))

    ranked.sort(reverse=True)
    matched: list[str] = []
    for _q, _neg_idx, raw_tag in ranked:
        base = raw_tag.replace("_", "-").split("-", 1)[0].strip().lower()
        if base in _BASE_TO_LOCALE:
            loc = _BASE_TO_LOCALE[base]
            if loc not in matched:
                matched.append(loc)

    geo_loc = country_to_locale(country_code)

    if matched:
        primary = matched[0]
        if primary != "en":
            return primary
        # Primary is English: check if a regional/secondary language matches the machine's country
        if geo_loc and geo_loc in matched:
            return geo_loc
        if geo_loc:
            return geo_loc
        return primary

    return geo_loc or "en"


def os_locale_tag() -> str:
    """Detect the local machine's OS locale and map it to a supported catalog code."""
    if os.name == "nt":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(85)
            if ctypes.windll.kernel32.GetUserDefaultLocaleName(buf, 85) and buf.value:
                return canon_locale(buf.value)
        except Exception:
            pass
    for env_key in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        val = (os.environ.get(env_key) or "").strip()
        if val and val.upper() not in ("C", "POSIX"):
            return canon_locale(val)
    try:
        loc = _py_locale.getlocale()[0]
        if loc:
            return canon_locale(loc)
    except Exception:
        pass
    return "en"


def _load_catalog(loc: str) -> Translations:
    with _CATALOG_LOCK:
        cached = _CATALOG_CACHE.get(loc)
        if cached is not None:
            return cached

        # Auto-compile .po -> .mo if .mo is missing (helpful in dev)
        po_path = TRANSLATIONS_DIR / loc / "LC_MESSAGES" / "messages.po"
        mo_path = TRANSLATIONS_DIR / loc / "LC_MESSAGES" / "messages.mo"
        if po_path.exists() and not mo_path.exists():
            with contextlib.suppress(Exception):
                from babel.messages.mofile import write_mo
                from babel.messages.pofile import read_po
                with po_path.open("rb") as pf:
                    cat = read_po(pf, locale=loc)
                with mo_path.open("wb") as mf:
                    write_mo(mf, cat)

        trans = Translations.load(str(TRANSLATIONS_DIR), locales=[loc], domain="messages")
        _CATALOG_CACHE[loc] = trans
        return trans


def clear_catalog_cache() -> None:
    with _CATALOG_LOCK:
        _CATALOG_CACHE.clear()


def t(msgid: str, locale_str: str | None = None) -> str:
    """Translate an English msgid into the requested locale using GNU gettext / Babel."""
    if not msgid:
        return msgid
    loc = canon_locale(locale_str)
    if loc in ("en", "auto"):
        return msgid
    try:
        trans = _load_catalog(loc)
        out = trans.gettext(msgid)
        return out if out else msgid
    except Exception:
        return msgid
