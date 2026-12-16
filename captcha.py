"""captcha.py — Self-hosted open-source Proof-of-Work CAPTCHA (ALTCHA SHA-256 protocol).

Zero external services, zero tracking, zero cookies.
Specification: https://altcha.org/docs/complexity/
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from typing import Callable
from urllib.parse import parse_qs

_MEM_LOCK = threading.Lock()
_MEM_USED: dict[str, float] = {}


def _mem_consume(challenge: str, expires_at: float) -> bool:
    now = time.time()
    with _MEM_LOCK:
        for k in [k for k, exp in _MEM_USED.items() if exp < now]:
            _MEM_USED.pop(k, None)
        if challenge in _MEM_USED:
            return False
        _MEM_USED[challenge] = expires_at
        return True


def create_challenge(
    secret_key: str,
    *,
    max_number: int = 50000,
    ttl_seconds: int = 300,
) -> dict:
    """Generate a signed SHA-256 Proof-of-Work challenge."""
    expires = int(time.time()) + int(ttl_seconds)
    salt = f"{secrets.token_hex(12)}?expires={expires}"
    number = secrets.randbelow(int(max_number) + 1)
    challenge = hashlib.sha256(f"{salt}{number}".encode("utf-8")).hexdigest()
    signature = hmac.new(
        secret_key.encode("utf-8"),
        challenge.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "algorithm": "SHA-256",
        "challenge": challenge,
        "maxnumber": int(max_number),
        "salt": salt,
        "signature": signature,
    }


def _extract_expires(salt: str) -> float | None:
    if "?" not in salt:
        return None
    query = salt.split("?", 1)[1]
    vals = parse_qs(query).get("expires")
    if not vals:
        return None
    try:
        return float(vals[0])
    except Exception:
        return None


def verify_solution(
    payload_b64: str | None,
    secret_key: str,
    *,
    consume_fn: Callable[[str, float], bool] | None = None,
) -> tuple[bool, str]:
    """Verify a base64-encoded ALTCHA JSON payload in constant time with
    expiration and single-use replay protection.
    """
    raw_b64 = (payload_b64 or "").strip()
    if not raw_b64:
        return False, "missing"

    try:
        decoded = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        data = json.loads(decoded.decode("utf-8"))
    except Exception:
        return False, "malformed"

    if not isinstance(data, dict):
        return False, "malformed"

    alg = str(data.get("algorithm") or "").upper()
    challenge = str(data.get("challenge") or "").strip().lower()
    salt = str(data.get("salt") or "")
    signature = str(data.get("signature") or "").strip().lower()
    number = data.get("number")

    if alg != "SHA-256" or not challenge or not salt or not signature:
        return False, "invalid_fields"
    if not isinstance(number, int) or isinstance(number, bool) or number < 0:
        return False, "invalid_number"

    expires = _extract_expires(salt)
    if expires is None or expires < time.time():
        return False, "expired"

    expected_challenge = hashlib.sha256(f"{salt}{number}".encode("utf-8")).hexdigest()
    if not hmac.compare_digest(expected_challenge, challenge):
        return False, "bad_hash"

    expected_sig = hmac.new(
        secret_key.encode("utf-8"),
        challenge.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected_sig, signature):
        return False, "bad_signature"

    consumer = consume_fn or _mem_consume
    try:
        if not consumer(challenge, expires):
            return False, "replayed"
    except Exception:
        if not _mem_consume(challenge, expires):
            return False, "replayed"

    return True, "ok"
