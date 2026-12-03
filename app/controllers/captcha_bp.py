"""Public CAPTCHA challenge endpoint."""

from flask import Blueprint, jsonify

from app.utils.captcha import issue_captcha

bp = Blueprint("captcha", __name__)


@bp.get("/api/captcha")
def get_captcha():
    """Issue a short-lived math CAPTCHA for public request submission."""
    return jsonify(issue_captcha())
