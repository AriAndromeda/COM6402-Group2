"""Signed math CAPTCHA for public support-request submissions.

Limitations
-----------
The challenge is a simple arithmetic puzzle. It slows casual bots but is not
strong against targeted automation. Pair it with rate limiting and, for
production hardening, a stronger CAPTCHA provider if needed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from typing import Any

DEFAULT_TTL_SECONDS = 10 * 60
MAX_ANSWER_CHARS = 10
MAX_TOKEN_CHARS = 512
ISSUE_RATE_LIMIT = 30  # challenges per IP per rolling minute
_RATE_LOCK = threading.Lock()


def _env_name() -> str:
    return os.environ.get("HEATSHIELD_ENV", "development").strip().lower()


def _is_dev_like(app) -> bool:
    if app is not None and app.config.get("TESTING"):
        return True
    if os.environ.get("HEATSHIELD_ALLOW_INSECURE_CAPTCHA", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return True
    return _env_name() in ("", "development", "dev", "local", "test")


def captcha_secret_status(app) -> tuple[bool, str]:
    """Return whether CAPTCHA crypto is ready and an error message if not."""
    configured = os.environ.get("HEATSHIELD_CAPTCHA_SECRET", "").strip()
    if configured:
        return True, ""
    if _is_dev_like(app):
        return True, ""
    return (
        False,
        "HEATSHIELD_CAPTCHA_SECRET must be set outside development",
    )


def _captcha_secret(app) -> str | None:
    """Secret used to sign captcha tokens.

    Production/staging require ``HEATSHIELD_CAPTCHA_SECRET``. Development and
    tests use a process-local ephemeral secret (never a shared predictable
    default string).
    """
    configured = os.environ.get("HEATSHIELD_CAPTCHA_SECRET", "").strip()
    if configured:
        return configured
    if not _is_dev_like(app):
        return None
    return app.extensions.setdefault(
        "heatshield_captcha_ephemeral_secret",
        secrets.token_hex(32),
    )


def _sign(app, payload: str) -> str | None:
    secret = _captcha_secret(app)
    if secret is None:
        return None
    return hmac.new(
        secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _rate_buckets(app) -> dict[str, list[float]]:
    return app.extensions.setdefault("heatshield_captcha_issue_rate", {})


def check_issue_rate_limit(app, client_ip: str | None) -> tuple[bool, str]:
    """Limit how quickly one client can mint new CAPTCHA challenges."""
    ip = (client_ip or "unknown").strip() or "unknown"
    now = time.time()
    window_start = now - 60
    with _RATE_LOCK:
        buckets = _rate_buckets(app)
        stamps = [ts for ts in buckets.get(ip, []) if ts >= window_start]
        if len(stamps) >= ISSUE_RATE_LIMIT:
            buckets[ip] = stamps
            return False, "Too many CAPTCHA requests; try again shortly"
        stamps.append(now)
        buckets[ip] = stamps
    return True, ""


def _purge_expired_nonces(app, now: int | None = None, *, commit: bool = True) -> None:
    """Delete expired nonce rows. Uses SQL text to avoid ORM cache quirks."""
    from app.database import db

    cutoff = int(time.time()) if now is None else int(now)
    db.session.execute(
        db.text("DELETE FROM captcha_nonce WHERE expires_at < :cutoff"),
        {"cutoff": cutoff},
    )
    if commit:
        db.session.commit()


def _claim_nonce(app, nonce: str, expires_at: int) -> bool:
    """Persist a one-time nonce claim. False if already claimed.

    Commits immediately so concurrent workers / processes share the claim
    via the application database (survives restarts).
    """
    from app.database import db

    _purge_expired_nonces(app, commit=False)
    try:
        db.session.execute(
            db.text(
                "INSERT INTO captcha_nonce (nonce, expires_at) "
                "VALUES (:nonce, :expires_at)"
            ),
            {"nonce": nonce, "expires_at": int(expires_at)},
        )
        db.session.commit()
        return True
    except Exception:
        db.session.rollback()
        return False


def issue_captcha(app, *, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> dict[str, Any]:
    """Create a short-lived addition challenge and signed token."""
    ready, error = captcha_secret_status(app)
    if not ready:
        raise RuntimeError(error)

    left = secrets.randbelow(9) + 1
    right = secrets.randbelow(9) + 1
    nonce = secrets.token_hex(8)
    expires_at = int(time.time()) + max(30, int(ttl_seconds))
    payload = f"{left}:{right}:{expires_at}:{nonce}"
    signature = _sign(app, payload)
    if signature is None:
        raise RuntimeError("HEATSHIELD_CAPTCHA_SECRET must be set outside development")
    token = base64.urlsafe_b64encode(
        f"{payload}:{signature}".encode("utf-8")
    ).decode("ascii")
    return {
        "captcha_token": token,
        "question": f"What is {left} + {right}?",
        "expires_in": expires_at - int(time.time()),
    }


def _parse_token(app, token: str) -> tuple[int, int, int, str] | None:
    if not isinstance(token, str) or not token.strip():
        return None
    if len(token) > MAX_TOKEN_CHARS:
        return None
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeError):
        return None

    parts = raw.rsplit(":", 1)
    if len(parts) != 2:
        return None
    payload, signature = parts
    expected = _sign(app, payload)
    if expected is None or not hmac.compare_digest(signature, expected):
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
    if not nonce or len(nonce) > 64:
        return None
    return left, right, expires_at, nonce


def _normalise_answer(answer: Any) -> tuple[str | None, str]:
    """Return (answer_text, error). Never raises on malformed input."""
    if isinstance(answer, bool) or answer is None:
        return None, "captcha_answer is required"
    if isinstance(answer, int):
        answer_text = str(answer)
    elif isinstance(answer, str):
        answer_text = answer.strip()
    else:
        return None, "captcha_answer is incorrect"

    if not answer_text:
        return None, "captcha_answer is required"
    if len(answer_text) > MAX_ANSWER_CHARS:
        return None, "captcha_answer is incorrect"
    # Require ASCII decimal digits only. str.isdigit() accepts Unicode digits
    # (e.g. superscripts) that int() cannot convert and would raise ValueError.
    if not answer_text.isascii() or not answer_text.isdigit():
        return None, "captcha_answer is incorrect"
    return answer_text, ""


def verify_captcha(app, token: Any, answer: Any) -> tuple[bool, str]:
    """Validate a captcha answer. On success the token cannot be reused."""
    ready, error = captcha_secret_status(app)
    if not ready:
        return False, error

    if not isinstance(token, str):
        return False, "captcha_token is invalid"

    parsed = _parse_token(app, token)
    if parsed is None:
        return False, "captcha_token is invalid"

    left, right, expires_at, nonce = parsed
    now = int(time.time())
    if expires_at < now:
        _purge_expired_nonces(app, now)
        return False, "captcha_token has expired"

    answer_text, answer_error = _normalise_answer(answer)
    if answer_text is None:
        return False, answer_error
    if int(answer_text) != left + right:
        return False, "captcha_answer is incorrect"

    if not _claim_nonce(app, nonce, expires_at):
        return False, "captcha_token has already been used"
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
