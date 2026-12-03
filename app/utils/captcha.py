"""Signed math CAPTCHA for public support-request submissions."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from typing import Any

DEFAULT_TTL_SECONDS = 10 * 60


def _captcha_secret() -> str:
    """Secret used to sign captcha tokens (env override for deployments)."""
    configured = os.environ.get("HEATSHIELD_CAPTCHA_SECRET", "").strip()
    if configured:
        return configured
    # Stable local/dev default — override in real deployments.
    return "heatshield-dev-captcha-secret"


def _sign(payload: str) -> str:
    return hmac.new(
        _captcha_secret().encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _used_token_store(app) -> set[str]:
    return app.extensions.setdefault("heatshield_captcha_used", set())


def issue_captcha(*, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> dict[str, Any]:
    """Create a short-lived addition challenge and signed token."""
    left = secrets.randbelow(9) + 1
    right = secrets.randbelow(9) + 1
    nonce = secrets.token_hex(8)
    expires_at = int(time.time()) + max(30, int(ttl_seconds))
    payload = f"{left}:{right}:{expires_at}:{nonce}"
    token = base64.urlsafe_b64encode(
        f"{payload}:{_sign(payload)}".encode("utf-8")
    ).decode("ascii")
    return {
        "captcha_token": token,
        "question": f"What is {left} + {right}?",
        "expires_in": expires_at - int(time.time()),
    }


def _parse_token(token: str) -> tuple[int, int, int, str] | None:
    if not isinstance(token, str) or not token.strip():
        return None
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeError):
        return None

    parts = raw.rsplit(":", 1)
    if len(parts) != 2:
        return None
    payload, signature = parts
    if not hmac.compare_digest(signature, _sign(payload)):
        return None

    fields = payload.split(":")
    if len(fields) != 4:
        return None
    left_s, right_s, expires_s, nonce = fields
    try:
        left = int(left_s)
        right = int(right_s)
        expires_at = int(expires_s)
    except ValueError:
        return None
    if not nonce:
        return None
    return left, right, expires_at, nonce


def verify_captcha(app, token: Any, answer: Any) -> tuple[bool, str]:
    """Validate a captcha answer. On success the token cannot be reused."""
    parsed = _parse_token(token if isinstance(token, str) else "")
    if parsed is None:
        return False, "captcha_token is invalid"

    left, right, expires_at, nonce = parsed
    if expires_at < int(time.time()):
        return False, "captcha_token has expired"

    used = _used_token_store(app)
    if nonce in used:
        return False, "captcha_token has already been used"

    if isinstance(answer, bool) or not isinstance(answer, (str, int)):
        return False, "captcha_answer is required"
    answer_text = str(answer).strip()
    if not answer_text.isdigit():
        return False, "captcha_answer is incorrect"
    if int(answer_text) != left + right:
        return False, "captcha_answer is incorrect"

    used.add(nonce)
    return True, ""


def captcha_is_required(app) -> bool:
    """Whether public create must include a solved captcha.

    Defaults to required outside the Flask test client. Override with
    ``CAPTCHA_REQUIRED`` (bool) or ``HEATSHIELD_CAPTCHA_REQUIRED``
    (``true``/``false``).
    """
    if "CAPTCHA_REQUIRED" in app.config:
        return bool(app.config["CAPTCHA_REQUIRED"])
    env = os.environ.get("HEATSHIELD_CAPTCHA_REQUIRED", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    return not bool(app.config.get("TESTING"))
