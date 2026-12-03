"""LLM adapter and AI triage controller (US13 / US08a / US08b / US08c).

US13 – configurable LLM integration (Sprint 1 attempt): mock provider by
default; live OpenAI-compatible calls are opt-in via HEATSHIELD_LLM_* env
vars (see the ``llm_adapter`` module). Credentials never leave the process.

US08a/US08b – AI triage drafts: generated suggestions are persisted as
isolated ``triage_draft`` rows for staff review. They never auto-apply to
the stored support request or any bookings, and concurrent reject/abandon
attempts are settled by a conditional UPDATE so exactly one close wins.

US08c – staff may edit pending drafts, then approve (apply category/priority
to the live request) or reject/abandon. Decisions are audit-logged.
"""

import json
import unicodedata
from datetime import datetime, timezone

from flask import Blueprint, g, jsonify, request
from sqlalchemy import update

# Resolve decrypt_field through the ``app`` package at call time so tests can
# monkey-patch ``app.decrypt_field`` exactly as they did against the old
# monolithic app.py (see test_us19's ``encryption_key`` fixture).
import app

from app.database import db
from app.models.audit_log import AuditLog
from app.models.booking import Booking
from app.models.cooling_centre import CoolingCentre
from app.models.support_request import SupportRequest
from app.models.triage_draft import TriageDraft
from app.utils.auth import require_staff
from app.utils.validation import (
    ALLOWED_CATEGORIES,
    ALLOWED_PRIORITIES,
    validate_enum,
)

from llm_adapter import MAX_PROMPT_LENGTH, get_adapter
from triage import generate_triage_draft

bp = Blueprint("llm", __name__)


@bp.after_request
def _prevent_triage_caching(response):
    if request.endpoint not in ("llm.llm_status", "llm.llm_generate"):
        response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------------------
# US13 – LLM adapter status and generate (Sprint 1 attempt).
# ---------------------------------------------------------------------------
@bp.get("/api/llm/status")
def llm_status():
    """Return non-secret LLM adapter configuration."""
    return jsonify(get_adapter().public_status())


@bp.post("/api/llm/generate")
@require_staff("staff", "supervisor")
def llm_generate():
    """Generate advice text via the configured LLM adapter.

    Staff-only. Defaults to mock mode. Live providers read HEATSHIELD_LLM_*
    env vars. Credentials are never included in the JSON response.
    Only fictional case text should be sent to external providers.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Send a JSON object"}), 400

    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return jsonify({"error": "prompt is required"}), 400

    cleaned = prompt.strip()
    if len(cleaned) > MAX_PROMPT_LENGTH:
        return jsonify({
            "error": (
                f"prompt must be {MAX_PROMPT_LENGTH} characters or fewer"
            )
        }), 400

    result = get_adapter().generate(cleaned)
    return jsonify(result)


# ---------------------------------------------------------------------------
# US08a/US08b/US08c – AI triage drafts (isolated until staff decide).
# ---------------------------------------------------------------------------
def _snapshot_request(record):
    return {
        "description": record.description,
        "category": record.category,
        "area": record.area,
        "priority": record.priority,
        "status": record.status,
        "updated_at": str(record.updated_at),
    }


def _snapshot_booking(booking):
    return {
        "id": booking.id,
        "request_id": booking.request_id,
        "centre_id": booking.centre_id,
        "booking_date": booking.booking_date,
        "booking_time": booking.booking_time,
        "spaces_required": booking.spaces_required,
        "status": booking.status,
    }


def _original_snapshot(suggestion):
    path = suggestion.get("generation_path")
    reason = suggestion.get("fallback_reason")
    if reason not in ("external_calls_disabled", "rate_limit", "timeout", "provider_error"):
        reason = None
    if path == "incomplete_guard":
        source = "insufficient_information"
    elif path == "llm_adapter_structured_fallback":
        source = "structured_fallback"
        reason = reason or "invalid_provider_response"
    else:
        source = "live" if suggestion.get("is_live") else "simulation"
    fields = (*_ASSESSMENT_EDIT_FIELDS, "provider", "mode", "model", "generation_path", "attempted_provider",
              "incomplete", "missing_fields")
    return app.encrypt_field(json.dumps({
        **{field: suggestion.get(field) for field in fields},
        "source": source, "fallback_reason": reason,
    }))


def _persist_triage_draft(request_id, suggestion, reviewed_at):
    """Store a generated suggestion as an isolated draft row."""
    draft = TriageDraft(
        request_id=request_id,
        summary=suggestion.get("summary", ""),
        category=suggestion.get("category", "welfare"),
        priority=suggestion.get("priority", "medium"),
        rationale=suggestion.get("rationale", ""),
        support_option=suggestion.get("support_option", ""),
        incomplete=bool(suggestion.get("incomplete")),
        missing_fields_json=json.dumps(list(suggestion.get("missing_fields") or [])),
        status="pending_review",
        applied=False,
        provider=suggestion.get("provider"),
        mode=suggestion.get("mode"),
        model=suggestion.get("model"),
        simulated=bool(suggestion.get("simulated", True)),
        is_live=bool(suggestion.get("is_live", False)),
        generation_path=suggestion.get("generation_path"),
        original_snapshot=_original_snapshot(suggestion),
        reviewed_request_updated_at=reviewed_at,
    )
    db.session.add(draft)
    db.session.commit()
    return draft


def _close_triage_draft(draft, new_status, *, revision, staff_id=None, decision_note=None):
    """Mark a draft rejected/abandoned without touching live records.

    Uses a conditional UPDATE so only one concurrent close can win when two
    staff reject/abandon the same pending draft at once. Does not commit —
    callers must commit together with any audit row.
    """
    if draft.status == new_status and draft.applied is False:
        return draft, False

    now = datetime.now(timezone.utc)
    values = {
        "status": new_status,
        "applied": False,
        "updated_at": now,
        "decided_by_staff_id": staff_id,
        "decided_at": now,
        "revision": TriageDraft.revision + 1,
    }
    if decision_note is not None:
        values["decision_note"] = decision_note

    result = db.session.execute(
        update(TriageDraft)
        .where(
            TriageDraft.id == draft.id,
            TriageDraft.status == "pending_review",
            TriageDraft.revision == revision,
        )
        .values(**values)
    )

    if result.rowcount != 1:
        # Do not roll back the whole session: a prior close in this
        # transaction (tests / batched work) must remain visible.
        db.session.refresh(draft)
        return draft, None

    db.session.flush()
    db.session.refresh(draft)
    return draft, True


def _record_triage_decision(staff_id, action, draft_id):
    """Queue an audit row linking the staff decision to the draft.

    Does not commit — callers must commit with the draft change.
    """
    audit = AuditLog(
        staff_user_id=staff_id,
        action=action,
        resource_type="triage_draft",
        resource_id=draft_id,
    )
    db.session.add(audit)
    return audit


def ensure_triage_draft_us08c_columns():
    """Add US08c decision columns when upgrading an existing triage_draft table.

    Safe to call repeatedly. New databases already get these columns from
    ``db.create_all()`` via the TriageDraft model.
    """
    column_defs = (
        "ADD COLUMN last_edited_by_staff_id INTEGER",
        "ADD COLUMN staff_assessment_edited BOOLEAN DEFAULT 0 NOT NULL",
        "ADD COLUMN decided_by_staff_id INTEGER",
        "ADD COLUMN decided_at DATETIME",
        "ADD COLUMN decision_note TEXT",
    )
    for column_def in column_defs:
        try:
            db.session.execute(
                db.text(f"ALTER TABLE triage_draft {column_def}")
            )
            db.session.commit()
        except Exception:
            db.session.rollback()


def _review_payload(draft):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, (jsonify({"error": "Send a JSON object with a revision"}), 400)
    revision = data.get("revision")
    if type(revision) is not int or revision < 0:
        return None, (jsonify({"error": "revision must be a non-negative integer"}), 400)
    if revision != draft.revision:
        return None, (jsonify({
            "error": "Draft changed; reload before reviewing",
            "draft": draft.to_dict(),
        }), 409)
    return data, None


# Fields that count as a substantive staff assessment (US08c / US21).
_ASSESSMENT_EDIT_FIELDS = (
    "summary",
    "category",
    "priority",
    "rationale",
    "support_option",
)


_ASSESSMENT_TEXT_FIELDS = ("summary", "rationale", "support_option")


def _assessment_text(text):
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return "".join(character for character in normalized if character.isalnum())


def _draft_approval_block_reason(draft):
    """Return an error string if *draft* is not ready for staff approval."""
    if bool(draft.incomplete) or bool(draft.missing_fields):
        return (
            "Incomplete drafts cannot be approved; edit or reject them"
        )
    for field in _ASSESSMENT_EDIT_FIELDS:
        value = getattr(draft, field, None)
        if not isinstance(value, str) or not value.strip():
            return (
                "Incomplete drafts cannot be approved; edit or reject them"
            )
    original = draft.original_recommendation
    if draft.original_snapshot is not None and original is None:
        return "The original recommendation could not be recovered; write a new staff assessment"
    if draft.generation_path == "incomplete_guard" and (
        original is None or any(
            _assessment_text(getattr(draft, field)) in ("", _assessment_text(original[field]))
            for field in _ASSESSMENT_TEXT_FIELDS
        )
    ):
        return (
            "Incomplete drafts need a staff assessment before approval; replace the "
            "placeholder summary, rationale and support option, or write a new staff assessment"
        )
    return None


@bp.post("/api/requests/<int:request_id>/triage/assessments")
@require_staff("staff", "supervisor")
def create_triage_assessment(request_id):
    record = db.session.get(SupportRequest, request_id)
    if record is None:
        return jsonify({"error": "Support request not found"}), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Send a JSON object"}), 400
    values = {}
    for field in _ASSESSMENT_EDIT_FIELDS:
        value = data.get(field)
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 2000:
            return jsonify({"error": f"{field} must contain 1 to 2000 characters"}), 400
        values[field] = value.strip()
    for field, allowed in (("category", ALLOWED_CATEGORIES), ("priority", ALLOWED_PRIORITIES)):
        values[field], error = validate_enum(values[field], field, allowed)
        if error:
            return jsonify({"error": error}), 400
    draft = TriageDraft(
        request_id=request_id, origin="staff", simulated=False,
        reviewed_request_updated_at=record.updated_at,
        last_edited_by_staff_id=g.current_staff.id, staff_assessment_edited=True, **values,
    )
    try:
        db.session.add(draft)
        db.session.flush()
        _record_triage_decision(g.current_staff.id, "triage_assessment_created", draft.id)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return jsonify(draft.to_dict()), 201


@bp.post("/api/requests/<int:request_id>/triage")
@require_staff("staff", "supervisor")
def triage_support_request(request_id):
    """Generate an AI triage *draft* for a support request.

    Persists the suggestion in ``triage_draft`` (US08b isolation). Does not
    modify the stored support request or any bookings.
    """
    record = db.session.get(SupportRequest, request_id)
    if record is None:
        return jsonify({"error": "Support request not found"}), 404

    # Snapshot fields before triage so tests can prove nothing was applied.
    before = _snapshot_request(record)
    bookings_before = [
        _snapshot_booking(b)
        for b in db.session.scalars(
            db.select(Booking).where(Booking.request_id == request_id)
        ).all()
    ]

    # Description is encrypted at rest (US19); area stays plaintext so list
    # filters and dashboards can match on it. Decrypting plaintext area under
    # a live key fails Fernet and used to feed triage the "[encrypted]" sentinel.
    draft_input = {
        "description": app.decrypt_field(record.description),
        "category": record.category,
        "area": record.area,
        "priority": record.priority,
        "status": record.status,
    }
    reviewed_at = record.updated_at
    suggestion = generate_triage_draft(draft_input)
    draft_row = _persist_triage_draft(request_id, suggestion, reviewed_at)

    # Re-load and confirm the persisted request/bookings are unchanged.
    db.session.refresh(record)
    after = _snapshot_request(record)
    bookings_after = [
        _snapshot_booking(b)
        for b in db.session.scalars(
            db.select(Booking).where(Booking.request_id == request_id)
        ).all()
    ]
    unchanged = before == after and bookings_before == bookings_after

    # Provider/mode/simulated come from the adapter call inside triage — not
    # from a separate status lookup that could disagree with how the draft
    # was actually produced.
    return jsonify({
        "request_id": record.id,
        "draft_id": draft_row.id,
        "draft": True,
        "status": "pending_review",
        "applied": False,
        "request_unchanged": unchanged,
        "bookings_unchanged": unchanged,
        "suggestion": {
            key: suggestion[key]
            for key in (
                "summary",
                "category",
                "priority",
                "rationale",
                "support_option",
                "incomplete",
                "missing_fields",
                "draft",
                "status",
                "applied",
            )
            if key in suggestion
        },
        "provider": suggestion.get("provider"),
        "mode": suggestion.get("mode"),
        "model": suggestion.get("model"),
        "simulated": suggestion.get("simulated"),
        "is_live": suggestion.get("is_live"),
        "generation_path": suggestion.get("generation_path"),
        "review_note": (
            "Draft only — staff must review before any category, priority, "
            "or support action is confirmed. Stored separately from the "
            "confirmed request (US08b)."
        ),
    })


@bp.get("/api/requests/<int:request_id>/triage/drafts")
@require_staff("staff", "supervisor")
def list_triage_drafts(request_id):
    """List isolated triage drafts for a support request (US08b)."""
    record = db.session.get(SupportRequest, request_id)
    if record is None:
        return jsonify({"error": "Support request not found"}), 404

    drafts = db.session.scalars(
        db.select(TriageDraft)
        .where(TriageDraft.request_id == request_id)
        .order_by(TriageDraft.id.desc())
    ).all()
    return jsonify({
        "request_id": request_id,
        "count": len(drafts),
        "drafts": [
            draft.to_dict() | {
                "request_review_current": draft.reviewed_request_updated_at == record.updated_at,
            }
            for draft in drafts
        ],
    })


@bp.get("/api/triage-drafts/<int:draft_id>")
@require_staff("staff", "supervisor")
def get_triage_draft(draft_id):
    """Fetch one isolated triage draft (US08b)."""
    draft = db.session.get(TriageDraft, draft_id)
    if draft is None:
        return jsonify({"error": "Triage draft not found"}), 404
    return jsonify(draft.to_dict())


@bp.patch("/api/triage-drafts/<int:draft_id>")
@require_staff("staff", "supervisor")
def edit_triage_draft(draft_id):
    """Staff review/edit of a pending triage draft (US08c). Does not apply."""
    draft = db.session.get(TriageDraft, draft_id)
    if draft is None:
        return jsonify({"error": "Triage draft not found"}), 404

    data, error = _review_payload(draft)
    if error is not None:
        return error

    editable = (
        "summary",
        "category",
        "priority",
        "rationale",
        "support_option",
        "incomplete",
        "missing_fields",
        "decision_note",
    )
    if not any(key in data for key in editable):
        return jsonify({
            "error": (
                "Provide at least one of: summary, category, priority, "
                "rationale, support_option, incomplete, missing_fields, "
                "decision_note"
            )
        }), 400

    record = db.session.get(SupportRequest, draft.request_id)
    before = _snapshot_request(record) if record is not None else None

    values = {}
    if "summary" in data:
        summary = data.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            return jsonify({"error": "summary must be a non-empty string"}), 400
        values["summary"] = summary.strip()
    if "rationale" in data:
        rationale = data.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            return jsonify({"error": "rationale must be a non-empty string"}), 400
        values["rationale"] = rationale.strip()
    if "support_option" in data:
        support_option = data.get("support_option")
        if not isinstance(support_option, str) or not support_option.strip():
            return jsonify({
                "error": "support_option must be a non-empty string"
            }), 400
        values["support_option"] = support_option.strip()
    if "category" in data:
        category, err = validate_enum(
            data.get("category"), "category", ALLOWED_CATEGORIES
        )
        if err:
            return jsonify({"error": err}), 400
        values["category"] = category
    if "priority" in data:
        priority, err = validate_enum(
            data.get("priority"), "priority", ALLOWED_PRIORITIES
        )
        if err:
            return jsonify({"error": err}), 400
        values["priority"] = priority
    if "incomplete" in data:
        if not isinstance(data.get("incomplete"), bool):
            return jsonify({"error": "incomplete must be a boolean"}), 400
        values["incomplete"] = data["incomplete"]
    if "missing_fields" in data:
        missing = data.get("missing_fields")
        if missing is None:
            missing = []
        if not isinstance(missing, list) or any(
            not isinstance(item, str) for item in missing
        ):
            return jsonify({
                "error": "missing_fields must be a list of strings"
            }), 400
        values["missing_fields_json"] = json.dumps(missing)
    if "decision_note" in data:
        note = data.get("decision_note")
        if note is not None and not isinstance(note, str):
            return jsonify({"error": "decision_note must be a string"}), 400
        values["decision_note"] = (
            note.strip() if isinstance(note, str) else None
        )

    values["last_edited_by_staff_id"] = g.current_staff.id
    values["updated_at"] = datetime.now(timezone.utc)
    values["revision"] = TriageDraft.revision + 1
    # Only a real content change counts as a staff assessment. Resubmitting
    # the AI's own summary/rationale/etc. must not unlock incomplete-guard
    # approval (US21).
    if any(
        field in values and values[field] != getattr(draft, field)
        for field in _ASSESSMENT_EDIT_FIELDS
    ):
        values["staff_assessment_edited"] = True

    try:
        # Claim the pending draft atomically so edit cannot race approve/reject.
        result = db.session.execute(
            update(TriageDraft)
            .where(
                TriageDraft.id == draft.id,
                TriageDraft.status == "pending_review",
                TriageDraft.applied.is_(False),
                TriageDraft.revision == data["revision"],
            )
            .values(**values)
        )
        if result.rowcount != 1:
            db.session.rollback()
            db.session.refresh(draft)
            return jsonify({
                "error": "Draft changed or is no longer pending; reload before editing",
                "draft": draft.to_dict(),
            }), 409

        db.session.refresh(draft)
        _record_triage_decision(g.current_staff.id, "triage_edit", draft.id)
        db.session.commit()
    except Exception:
        # Roll back before any error-handler logging can commit draft changes.
        db.session.rollback()
        raise

    if record is not None:
        db.session.refresh(record)
    after = _snapshot_request(record) if record is not None else None
    return jsonify({
        "draft_id": draft.id,
        "request_id": draft.request_id,
        "applied": False,
        "request_unchanged": before == after,
        "draft": draft.to_dict(),
        "review_note": (
            "Draft updated for staff review. Confirmed request was not "
            "changed until approve."
        ),
    })


@bp.post("/api/triage-drafts/<int:draft_id>/approve")
@require_staff("staff", "supervisor")
def approve_triage_draft(draft_id):
    """Approve a draft and apply category/priority to the live request."""
    draft = db.session.get(TriageDraft, draft_id)
    if draft is None:
        return jsonify({"error": "Triage draft not found"}), 404

    data, json_error = _review_payload(draft)
    if json_error is not None:
        return json_error

    decision_note = None
    if "decision_note" in data:
        note = data.get("decision_note")
        if note is not None and not isinstance(note, str):
            return jsonify({"error": "decision_note must be a string"}), 400
        decision_note = note.strip() if isinstance(note, str) else None

    record = db.session.get(SupportRequest, draft.request_id)
    if record is None:
        return jsonify({"error": "Support request not found"}), 404

    block_reason = _draft_approval_block_reason(draft)
    if block_reason is not None:
        return jsonify({
            "error": block_reason,
            "draft": draft.to_dict(),
            "applied": False,
        }), 400

    bookings_before = [
        _snapshot_booking(b)
        for b in db.session.scalars(
            db.select(Booking).where(Booking.request_id == draft.request_id)
        ).all()
    ]

    now = datetime.now(timezone.utc)
    values = {
        "status": "approved",
        "applied": True,
        "decided_by_staff_id": g.current_staff.id,
        "decided_at": now,
        "updated_at": now,
        "revision": TriageDraft.revision + 1,
    }
    if decision_note is not None:
        values["decision_note"] = decision_note

    try:
        # Claim the pending complete draft atomically, then apply + audit together.
        result = db.session.execute(
            update(TriageDraft)
            .where(
                TriageDraft.id == draft.id,
                TriageDraft.status == "pending_review",
                TriageDraft.incomplete.is_(False),
                TriageDraft.revision == data["revision"],
            )
            .values(**values)
        )
        if result.rowcount != 1:
            db.session.rollback()
            db.session.refresh(draft)
            block_reason = _draft_approval_block_reason(draft)
            if block_reason is not None and draft.status == "pending_review" and draft.revision == data["revision"]:
                return jsonify({
                    "error": block_reason,
                    "draft": draft.to_dict(),
                    "applied": False,
                }), 400
            return jsonify({
                "error": (
                    f"Draft changed or is already '{draft.status}'; reload before applying"
                ),
                "draft": draft.to_dict(),
                "applied": bool(draft.applied),
            }), 409

        db.session.refresh(draft)
        # Re-check effective completeness after the claim (flag alone is not enough).
        block_reason = _draft_approval_block_reason(draft)
        if block_reason is not None:
            db.session.rollback()
            db.session.refresh(draft)
            return jsonify({
                "error": block_reason,
                "draft": draft.to_dict(),
                "applied": False,
            }), 400

        changed = db.session.execute(
            update(SupportRequest)
            .where(
                SupportRequest.id == draft.request_id,
                SupportRequest.updated_at == draft.reviewed_request_updated_at,
            )
            .values(category=draft.category, priority=draft.priority, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount != 1:
            db.session.rollback()
            return jsonify({
                "error": "The confirmed request changed or has no recorded review version. "
                         "Review the confirmed request and save a new assessment.",
                "code": "request_review_stale",
                "applied": False,
            }), 409
        audit = _record_triage_decision(
            g.current_staff.id, "triage_approve", draft.id
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    db.session.refresh(record)
    db.session.refresh(draft)
    bookings_after = [
        _snapshot_booking(b)
        for b in db.session.scalars(
            db.select(Booking).where(Booking.request_id == draft.request_id)
        ).all()
    ]
    return jsonify({
        "draft_id": draft.id,
        "request_id": draft.request_id,
        "status": "approved",
        "applied": True,
        "bookings_unchanged": bookings_before == bookings_after,
        "request": record.to_dict(),
        "draft": draft.to_dict(),
        "audit": audit.to_dict(),
        "review_note": (
            "Draft approved by staff. Category and priority were saved on "
            "the support request; bookings were left unchanged."
        ),
    })


@bp.post("/api/triage-drafts/<int:draft_id>/reject")
@require_staff("staff", "supervisor")
def reject_triage_draft(draft_id):
    """Reject a draft without changing the confirmed request or bookings."""
    return _finalise_triage_draft(draft_id, "rejected")


@bp.post("/api/triage-drafts/<int:draft_id>/abandon")
@require_staff("staff", "supervisor")
def abandon_triage_draft(draft_id):
    """Abandon a draft without changing the confirmed request or bookings."""
    return _finalise_triage_draft(draft_id, "abandoned")


def _finalise_triage_draft(draft_id, new_status):
    draft = db.session.get(TriageDraft, draft_id)
    if draft is None:
        return jsonify({"error": "Triage draft not found"}), 404

    data, json_error = _review_payload(draft)
    if json_error is not None:
        return json_error

    decision_note = None
    if "decision_note" in data:
        note = data.get("decision_note")
        if note is not None and not isinstance(note, str):
            return jsonify({"error": "decision_note must be a string"}), 400
        decision_note = note.strip() if isinstance(note, str) else None

    record = db.session.get(SupportRequest, draft.request_id)
    before = _snapshot_request(record) if record is not None else None
    bookings_before = [
        _snapshot_booking(b)
        for b in db.session.scalars(
            db.select(Booking).where(Booking.request_id == draft.request_id)
        ).all()
    ]
    centres_before = {}
    for booking in bookings_before:
        centre = db.session.get(CoolingCentre, booking["centre_id"])
        if centre is not None:
            centres_before[centre.id] = centre.spaces_available

    try:
        draft, changed = _close_triage_draft(
            draft,
            new_status,
            staff_id=g.current_staff.id,
            decision_note=decision_note,
            revision=data["revision"],
        )
        if changed is None:
            return jsonify({
                "error": (
                    f"Draft is already '{draft.status}' and cannot become "
                    f"'{new_status}'"
                ),
                "draft": draft.to_dict(),
                "applied": False,
            }), 409

        audit = None
        if changed:
            audit = _record_triage_decision(
                g.current_staff.id,
                f"triage_{new_status}",
                draft.id,
            )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    db.session.refresh(draft)

    if record is not None:
        db.session.refresh(record)
    after = _snapshot_request(record) if record is not None else None
    bookings_after = [
        _snapshot_booking(b)
        for b in db.session.scalars(
            db.select(Booking).where(Booking.request_id == draft.request_id)
        ).all()
    ]
    centres_after = {}
    for booking in bookings_after:
        centre = db.session.get(CoolingCentre, booking["centre_id"])
        if centre is not None:
            centres_after[centre.id] = centre.spaces_available

    payload = {
        "draft_id": draft.id,
        "request_id": draft.request_id,
        "status": draft.status,
        "applied": False,
        "changed": changed,
        "request_unchanged": before == after,
        "bookings_unchanged": bookings_before == bookings_after,
        "centres_unchanged": centres_before == centres_after,
        "draft": draft.to_dict(),
        "review_note": (
            f"Draft marked {new_status}. Confirmed request and booking "
            "records were left unchanged."
        ),
    }
    if audit is not None:
        payload["audit"] = audit.to_dict()
    return jsonify(payload)
