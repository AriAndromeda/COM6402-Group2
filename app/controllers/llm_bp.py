"""LLM adapter and AI triage controller (US13 / US08a / US08b / US20).

US13 – configurable LLM integration (Sprint 1 attempt): mock provider by
default; live OpenAI-compatible calls are opt-in via HEATSHIELD_LLM_* env
vars (see the ``llm_adapter`` module). Credentials never leave the process.

US08a/US08b – AI triage drafts: generated suggestions are persisted as
isolated ``triage_draft`` rows for staff review. They never auto-apply to
the stored support request or any bookings, and concurrent reject/abandon
attempts are settled by a conditional UPDATE so exactly one close wins.

US20 – medical-advice filter on generate/triage inputs and AI outputs.
"""

import json
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request
from sqlalchemy import update

# Resolve decrypt_field through the ``app`` package at call time so tests can
# monkey-patch ``app.decrypt_field`` exactly as they did against the old
# monolithic app.py (see test_us19's ``encryption_key`` fixture).
import app

from app.database import db
from app.models.booking import Booking
from app.models.cooling_centre import CoolingCentre
from app.models.support_request import SupportRequest
from app.models.triage_draft import TriageDraft
from app.utils.auth import require_staff
from app.utils.security import log_security_event

from llm_adapter import MAX_PROMPT_LENGTH, get_adapter
from medical_advice_filter import (
    assess_medical_advice_request,
    blocked_response_body,
    redact_medical_advice_text,
    scan_medical_advice_output,
)
from triage import generate_triage_draft

bp = Blueprint("llm", __name__)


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

    # US20: block diagnosis / prescription / treatment prompts before AI runs.
    decision = assess_medical_advice_request(cleaned)
    if decision.blocked:
        log_security_event(
            "MEDICAL_ADVICE_BLOCKED",
            decision.to_log_details(source="llm_generate_input"),
        )
        return jsonify(
            blocked_response_body(decision, source="llm_generate")
        ), 422

    result = get_adapter().generate(cleaned)
    output_decision = scan_medical_advice_output(result.get("text", ""))
    if output_decision.blocked:
        log_security_event(
            "MEDICAL_ADVICE_BLOCKED",
            output_decision.to_log_details(source="llm_generate_output"),
        )
        blocked = blocked_response_body(
            output_decision, source="llm_generate"
        )
        result = {
            **result,
            "text": redact_medical_advice_text(result.get("text", "")),
            "blocked": True,
            "filter": "medical_advice",
            "request_type": output_decision.request_type,
            "reason": output_decision.reason,
            "disclaimer": blocked["disclaimer"],
            "redirects": blocked["redirects"],
        }
    return jsonify(result)


# ---------------------------------------------------------------------------
# US08a/US08b – AI triage drafts (isolated, staff review only).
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


def _sanitize_triage_suggestion(suggestion, request_id):
    """Scan every triage text field and redact clinical AI content (US20).

    Unlike an early-exit loop, every field in ``summary`` / ``rationale`` /
    ``support_option`` is checked so unsafe text cannot remain in a sibling
    field after the first hit.
    """
    blocked_any = False
    for field in ("summary", "rationale", "support_option"):
        field_decision = scan_medical_advice_output(suggestion.get(field, ""))
        if not field_decision.blocked:
            continue
        blocked_any = True
        log_security_event(
            "MEDICAL_ADVICE_BLOCKED",
            field_decision.to_log_details(source=f"triage_output_{field}")
            + f"; request_id={request_id}",
        )
        suggestion[field] = redact_medical_advice_text(
            suggestion.get(field, "")
        )

    if blocked_any:
        suggestion["incomplete"] = True
        missing = suggestion.get("missing_fields") or []
        if isinstance(missing, list) and "clinical_review" not in missing:
            suggestion["missing_fields"] = [*missing, "clinical_review"]
        suggestion["support_option"] = (
            "Flag for clinical/medical pathway review "
            "(staff decision required) — AI clinical content was blocked"
        )
    return suggestion


def _persist_triage_draft(request_id, suggestion):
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
    )
    db.session.add(draft)
    db.session.commit()
    return draft


def _close_triage_draft(draft, new_status):
    """Mark a draft rejected/abandoned without touching live records.

    Uses a conditional UPDATE so only one concurrent close can win when two
    staff reject/abandon the same pending draft at once (US08b review).
    """
    if draft.status == new_status and draft.applied is False:
        return draft, False

    now = datetime.now(timezone.utc)
    result = db.session.execute(
        update(TriageDraft)
        .where(
            TriageDraft.id == draft.id,
            TriageDraft.status == "pending_review",
        )
        .values(
            status=new_status,
            applied=False,
            updated_at=now,
        )
    )

    if result.rowcount != 1:
        db.session.rollback()
        db.session.refresh(draft)
        return draft, None

    db.session.commit()
    db.session.refresh(draft)
    return draft, True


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

    draft_input = {
        "description": app.decrypt_field(record.description),
        "category": record.category,
        "area": app.decrypt_field(record.area),
        "priority": record.priority,
        "status": record.status,
    }
    # US20: block triage AI when the case text seeks clinical advice.
    triage_decision = assess_medical_advice_request(draft_input["description"])
    if triage_decision.blocked:
        log_security_event(
            "MEDICAL_ADVICE_BLOCKED",
            triage_decision.to_log_details(source="triage_input")
            + f"; request_id={request_id}",
        )
        body = blocked_response_body(triage_decision, source="triage")
        body.update({
            "request_id": record.id,
            "draft": False,
            "applied": False,
            "status": "blocked",
        })
        return jsonify(body), 422

    suggestion = generate_triage_draft(draft_input)
    suggestion = _sanitize_triage_suggestion(suggestion, request_id)
    draft_row = _persist_triage_draft(request_id, suggestion)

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
        "drafts": [d.to_dict() for d in drafts],
    })


@bp.get("/api/triage-drafts/<int:draft_id>")
@require_staff("staff", "supervisor")
def get_triage_draft(draft_id):
    """Fetch one isolated triage draft (US08b)."""
    draft = db.session.get(TriageDraft, draft_id)
    if draft is None:
        return jsonify({"error": "Triage draft not found"}), 404
    return jsonify(draft.to_dict())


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

    draft, changed = _close_triage_draft(draft, new_status)
    if changed is None:
        return jsonify({
            "error": (
                f"Draft is already '{draft.status}' and cannot become "
                f"'{new_status}'"
            ),
            "draft": draft.to_dict(),
            "applied": False,
        }), 409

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

    return jsonify({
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
    })
