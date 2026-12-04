"""Isolated AI triage draft model (US08b / US08c)."""

import json
from datetime import datetime, timezone

from app.database import db
from app.utils.encryption import decrypt_field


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
    origin = db.Column(db.String(12), nullable=False, default="ai")
    original_snapshot = db.Column(db.Text, nullable=True)
    reviewed_request_updated_at = db.Column(db.DateTime, nullable=True)
    revision = db.Column(db.Integer, nullable=False, default=0)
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
        original = self.original_recommendation
        snapshot_state = "available" if original is not None else (
            "missing" if self.original_snapshot is None else "unreadable"
        )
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
            "origin": self.origin,
            "original_recommendation": original,
            "original_snapshot_state": snapshot_state,
            "revision": self.revision,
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

    @property
    def original_recommendation(self):
        if self.original_snapshot is None:
            return None
        try:
            snapshot = json.loads(decrypt_field(self.original_snapshot))
        except (TypeError, ValueError):
            return None
        if not isinstance(snapshot, dict) or not all(
            isinstance(snapshot.get(field), str) and snapshot[field].strip()
            for field in ("summary", "rationale", "support_option")
        ):
            return None
        return snapshot
