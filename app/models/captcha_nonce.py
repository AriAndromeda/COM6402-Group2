"""One-time CAPTCHA nonce claims for replay protection."""

from app.database import db


class CaptchaNonce(db.Model):
    __tablename__ = "captcha_nonce"

    nonce = db.Column(db.String(64), primary_key=True)
    expires_at = db.Column(db.Integer, nullable=False, index=True)
