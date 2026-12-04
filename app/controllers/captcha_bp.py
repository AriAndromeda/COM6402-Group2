"""Public CAPTCHA challenge endpoint."""

from flask import Blueprint, current_app, jsonify, request

from app.utils.captcha import (
    captcha_secret_status,
    check_issue_rate_limit,
    issue_captcha,
)
from app.utils.security import log_security_event

bp = Blueprint("captcha", __name__)


@bp.get("/api/captcha")
def get_captcha():
    """Issue a short-lived math CAPTCHA for public request submission."""
    ready, error = captcha_secret_status(current_app)
    if not ready:
        log_security_event("CAPTCHA_MISCONFIGURED", error)
        return jsonify({"error": error}), 503

    allowed, rate_error = check_issue_rate_limit(
        current_app,
        request.remote_addr,
    )
    if not allowed:
        log_security_event("CAPTCHA_RATE_LIMITED", rate_error)
        return jsonify({"error": rate_error}), 429

    try:
        return jsonify(issue_captcha(current_app))
    except RuntimeError as exc:
        log_security_event("CAPTCHA_MISCONFIGURED", str(exc))
        return jsonify({"error": str(exc)}), 503
