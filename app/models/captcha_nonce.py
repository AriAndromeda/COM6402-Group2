"""Persisted CAPTCHA nonce claims (replay protection across restarts)."""

from app.database import db


class CaptchaNonce(db.Model):
    """One-time nonce for a solved/claimed CAPTCHA token."""

    __tablename__ = "captcha_nonce"

    nonce = db.Column(db.String(64), primary_key=True)
    expires_at = db.Column(db.Integer, nullable=False, index=True)
