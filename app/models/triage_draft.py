"""Isolated AI triage draft model (US08b / US08c)."""

import json
from datetime import datetime, timezone

from app.database import db


class TriageDraft(db.Model):
    """Persisted AI triage suggestion; applies only after staff approval (US08c)."""

    __tablename__ = "triage_draft"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(
        db.Integer,
        db.ForeignKey("support_request.id"),
        nullable=False,
        index=True,
    )
    summary = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(50), nullable=False)
    priority = db.Column(db.String(20), nullable=False)
    rationale = db.Column(db.Text, nullable=False)
    support_option = db.Column(db.Text, nullable=False)
    incomplete = db.Column(db.Boolean, nullable=False, default=False)
    missing_fields_json = db.Column(db.Text, nullable=False, default="[]")
    # pending_review | rejected | abandoned | approved
    status = db.Column(db.String(20), nullable=False, default="pending_review")
    applied = db.Column(db.Boolean, nullable=False, default=False)
    provider = db.Column(db.String(40), nullable=True)
    mode = db.Column(db.String(20), nullable=True)
    model = db.Column(db.String(80), nullable=True)
    simulated = db.Column(db.Boolean, nullable=False, default=True)
    is_live = db.Column(db.Boolean, nullable=False, default=False)
    generation_path = db.Column(db.String(60), nullable=True)
    # US08c accountability: who edited / decided.
    last_edited_by_staff_id = db.Column(
        db.Integer, db.ForeignKey("staff_user.id"), nullable=True
    )
    # True once staff edited assessment content (not only incomplete flags).
    staff_assessment_edited = db.Column(
        db.Boolean, nullable=False, default=False
    )
    decided_by_staff_id = db.Column(
        db.Integer, db.ForeignKey("staff_user.id"), nullable=True
    )
    decided_at = db.Column(db.DateTime(timezone=True), nullable=True)
    decision_note = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        now = datetime.now(timezone.utc)
        if self.created_at is None:
            self.created_at = now
        if self.updated_at is None:
            self.updated_at = now

    @property
    def missing_fields(self):
        try:
            data = json.loads(self.missing_fields_json or "[]")
        except json.JSONDecodeError:
            return []
        return data if isinstance(data, list) else []

    def to_dict(self):
        return {
            "id": self.id,
            "request_id": self.request_id,
            "summary": self.summary,
            "category": self.category,
            "priority": self.priority,
            "rationale": self.rationale,
            "support_option": self.support_option,
            "incomplete": bool(self.incomplete),
            "missing_fields": self.missing_fields,
            "draft": self.status == "pending_review" and not bool(self.applied),
            "status": self.status,
            "applied": bool(self.applied),
            "provider": self.provider,
            "mode": self.mode,
            "model": self.model,
            "simulated": bool(self.simulated),
            "is_live": bool(self.is_live),
            "generation_path": self.generation_path,
            "last_edited_by_staff_id": self.last_edited_by_staff_id,
            "staff_assessment_edited": bool(self.staff_assessment_edited),
            "decided_by_staff_id": self.decided_by_staff_id,
            "decided_at": (
                self.decided_at.isoformat() if self.decided_at else None
            ),
            "decision_note": self.decision_note,
            "created_at": str(self.created_at),
            "updated_at": str(self.updated_at),
        }
