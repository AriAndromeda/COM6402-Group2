"""Support request model (US04c)."""

from datetime import datetime, timezone

# Resolve encrypt/decrypt helpers through the ``app`` package at call time so
# tests can monkey-patch ``app.encrypt_field`` / ``app.decrypt_field`` exactly
# as they did against the old monolithic app.py (see test_us19's
# ``encryption_key`` fixture).
import app

from sqlalchemy import update
from sqlalchemy.types import String, TypeDecorator

from app.database import db
from app.utils.security import encode_for_output


class RequestTimestamp(TypeDecorator):
    """Read ISO request timestamps from SQLite, treating malformed values as missing."""

    impl = String(32)
    cache_ok = True

    def __init__(self, *, utc_aware=False):
        super().__init__()
        self.utc_aware = utc_aware

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.utcoffset() is not None:
            value = value.astimezone(timezone.utc)
        elif self.utc_aware:
            raise ValueError("A first-start timestamp must include a UTC offset")
        if not self.utc_aware:
            value = value.replace(tzinfo=None)
        return value.isoformat(sep=" ", timespec="microseconds")

    def process_result_value(self, value, dialect):
        if not isinstance(value, str) or len(value) < 19 or value[10] not in (" ", "T"):
            return None
        try:
            timestamp = datetime.fromisoformat(value)
            if timestamp.utcoffset() is not None:
                timestamp = timestamp.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            return None
        if self.utc_aware:
            return timestamp if timestamp.utcoffset() is not None else None
        return timestamp.replace(tzinfo=None)


class SupportRequest(db.Model):
    """A support request for the Heat Shield cooling-centres service.

    The ``area`` field is stored as provided (original casing preserved).
    Filter queries normalise area to lowercase so lookups are case-insensitive
    (e.g. ``?area=Bolton`` matches a record stored as "Bolton").
    """

    __tablename__ = "support_request"

    id = db.Column(db.Integer, primary_key=True)
    description = db.Column(db.String(500), nullable=False)
    category = db.Column(db.String(50), nullable=False)
    area = db.Column(db.String(80), nullable=False)
    priority = db.Column(db.String(20), nullable=False, default="medium")
    status = db.Column(db.String(20), nullable=False, default="new")
    created_at = db.Column(RequestTimestamp(), nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False)
    first_started_at = db.Column(RequestTimestamp(utc_aware=True), nullable=True)
    requester_name = db.Column(db.Text, nullable=True)
    merged_into_id = db.Column(db.Integer, db.ForeignKey("support_request.id"), nullable=True, index=True)
    original_at_merge = db.Column(db.Text, nullable=True)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        now = datetime.now(timezone.utc)
        if self.created_at is None:
            self.created_at = now
        if self.updated_at is None:
            self.updated_at = now

    def to_dict(self, *, include_first_started_at=False):
        """Turn a database object into JSON-friendly data."""
        # Decrypt first (if encryption is enabled). HTML escaping is not
        # applied here — Django templates escape on render.
        raw_description = app.decrypt_field(self.description)
        data = {
            "id": self.id,
            "description": encode_for_output(raw_description),
            "category": self.category,
            "area": encode_for_output(self.area),
            "priority": self.priority,
            "status": self.status,
            "created_at": str(self.created_at),
            "updated_at": str(self.updated_at),
        }
        if include_first_started_at:
            data["first_started_at"] = (
                self.first_started_at.isoformat() if self.first_started_at else None
            )
        return data


def _lock_active_request(request_id):
    """Acquire SQLite's write lock and verify the request is still active."""
    return db.session.execute(
        update(SupportRequest).where(
            SupportRequest.id == request_id, SupportRequest.merged_into_id.is_(None)
        ).values(merged_into_id=SupportRequest.merged_into_id)
        .execution_options(synchronize_session=False)
    ).rowcount == 1
