"""Persisted candidate pair and staff resolution."""

from datetime import datetime, timezone

from app.database import db
from app.models.support_request import RequestTimestamp


class DuplicateFlag(db.Model):
    __table_args__ = (
        db.UniqueConstraint("left_id", "right_id", name="uq_duplicate_request_pair"),
        db.CheckConstraint("left_id < right_id", name="ck_duplicate_request_pair_order"),
    )

    id = db.Column(db.Integer, primary_key=True)
    left_id = db.Column(db.Integer, db.ForeignKey("support_request.id"), nullable=False)
    right_id = db.Column(db.Integer, db.ForeignKey("support_request.id"), nullable=False, index=True)
    justification = db.Column(db.String(200), nullable=False)
    decision = db.Column(db.String(20), nullable=False, default="pending", index=True)
    reason = db.Column(db.Text, nullable=True)
    canonical_id = db.Column(db.Integer, db.ForeignKey("support_request.id"), nullable=True)
    created_at = db.Column(RequestTimestamp(utc_aware=True), nullable=False,
                           default=lambda: datetime.now(timezone.utc))
    decided_at = db.Column(RequestTimestamp(utc_aware=True), nullable=True)
    decided_by_staff_id = db.Column(db.Integer, db.ForeignKey("staff_user.id"), nullable=True)
