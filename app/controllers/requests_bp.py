"""Requests CRUD controller (US04c)."""

from datetime import timezone

from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy import case, literal, or_, update

# Resolve encrypt/decrypt helpers (and datetime for clock patching) through
# the ``app`` package at call time so tests can monkey-patch
# ``app.encrypt_field`` / ``app.datetime`` exactly as they did against the
# old monolithic app.py (see test_us19's ``encryption_key`` fixture and
# test_us12_first_start's Clock patch).
import app

from app.controllers.duplicates_bp import _duplicate_error, _flag_duplicates, _valid_requester_name
from app.database import db
from app.models.audit_log import AuditLog
from app.models.booking import Booking
from app.models.cooling_centre import CoolingCentre
from app.models.duplicate_flag import DuplicateFlag
from app.models.support_request import SupportRequest, _lock_active_request
from app.models.triage_draft import TriageDraft
from app.utils.auth import require_staff
from app.utils.captcha import captcha_is_required, verify_captcha
from app.utils.security import log_security_event, sanitize_input
from app.utils.validation import (
    ALLOWED_CATEGORIES,
    ALLOWED_PRIORITIES,
    ALLOWED_STATUSES,
    ENUM_FIELDS,
    MAX_AREA_LENGTH,
    MAX_DESCRIPTION_LENGTH,
    validate_enum,
)

bp = Blueprint("requests", __name__, url_prefix="/api/requests")


def _matches_free_text(record, needle):
    """Case-insensitive description substring or exact id match (dashboard parity).

    Description is decrypted first so search still works when US19 encryption
    at rest is enabled (ciphertext cannot be matched with SQL LIKE).
    """
    if needle == str(record.id):
        return True
    description = app.decrypt_field(record.description)
    if description is None:
        return False
    return needle in str(description).lower()


# ---------------------------------------------------------------------------
# READ — list all requests (staff-only; optionally filtered).
# ---------------------------------------------------------------------------
@bp.route("", methods=["GET"])
@require_staff("staff", "supervisor")
def list_requests():
    query = db.select(SupportRequest).where(SupportRequest.merged_into_id.is_(None))

    # Example: GET /api/requests?status=new&area=Bolton&q=water
    for field in ("category", "area", "priority", "status"):
        value = request.args.get(field)
        if value:
            if field == "area":
                query = query.where(
                    db.func.lower(getattr(SupportRequest, field)) == value.lower()
                )
            else:
                query = query.where(getattr(SupportRequest, field) == value)

    records = db.session.scalars(
        query.order_by(SupportRequest.id)
    ).all()

    # Free-text ``q`` (Sprint 2 hardening): filter after enum/area SQL so
    # encrypted descriptions can be decrypted before matching.
    raw_q = request.args.get("q")
    if isinstance(raw_q, str) and raw_q.strip():
        needle = raw_q.strip().lower()
        records = [
            record for record in records if _matches_free_text(record, needle)
        ]

    return jsonify([_serialize_request(record) for record in records])


# ---------------------------------------------------------------------------
# READ — one request by ID (staff-only).
# ---------------------------------------------------------------------------
@bp.route("/<int:request_id>", methods=["GET"])
@require_staff("staff", "supervisor")
def get_request(request_id):
    record = db.session.get(SupportRequest, request_id)
    if record is None:
        return jsonify({"error": "Request not found"}), 404
    return jsonify(_serialize_request(record))


# ---------------------------------------------------------------------------
# CREATE — receive JSON, validate, and save.
# ---------------------------------------------------------------------------
def _serialize_request(record):
    return record.to_dict(
        include_first_started_at=request.args.get("include") == "first_started_at"
    )


@bp.route("", methods=["POST"])
def create_request():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Send a JSON object"}), 400
    if "first_started_at" in data:
        return jsonify({"error": "Cannot set first_started_at"}), 400
    if "merged_into_id" in data:
        return jsonify({"error": "Cannot set merged_into_id"}), 400
    # Public create must not self-assign workflow state (staff use PATCH).
    if "status" in data:
        log_security_event("REJECTED_INPUT", "Public create attempted to set status")
        return jsonify({"error": "Cannot set status"}), 400

    captcha_token = data.get("captcha_token")
    captcha_answer = data.get("captcha_answer")
    captcha_fields_present = ("captcha_token" in data) or ("captcha_answer" in data)
    if captcha_is_required(current_app) or captcha_fields_present:
        ok, captcha_error = verify_captcha(
            current_app,
            captcha_token,
            captcha_answer,
        )
        if not ok:
            log_security_event("CAPTCHA_REJECTED", captcha_error)
            return jsonify({"error": captcha_error}), 400

    requester_name = data.get("requester_name")
    if requester_name is not None:
        requester_name = _valid_requester_name(requester_name)
        if requester_name is None:
            return jsonify({"error": "requester_name must contain 1 to 120 characters, including a letter or number"}), 400

    # US04a: required fields must be present and non-empty.
    for field in ("description", "category", "area"):
        val = data.get(field) if isinstance(data, dict) else None
        if not isinstance(val, str) or not val.strip():
            log_security_event("REJECTED_INPUT", f"Missing required field: {field}")
            return jsonify({"error": f"{field} is required"}), 400

    # Validate category against allowed values.
    cat_clean, err = validate_enum(data["category"], "category", ALLOWED_CATEGORIES)
    if err:
        log_security_event("REJECTED_INPUT", "Invalid category value")
        return jsonify({"error": err}), 400

    # Optional priority hint; status always starts as new for public create.
    priority_raw = data.get("priority")
    if isinstance(priority_raw, str) and priority_raw.strip():
        priority_clean, err = validate_enum(
            priority_raw, "priority", ALLOWED_PRIORITIES
        )
        if err:
            log_security_event("REJECTED_INPUT", "Invalid priority value")
            return jsonify({"error": err}), 400
    else:
        priority_clean = "medium"

    status_clean = "new"

    # Issue #2: enforce column length limits at the API boundary.
    desc_raw = data["description"].strip()
    if len(desc_raw) > MAX_DESCRIPTION_LENGTH:
        log_security_event(
            "REJECTED_INPUT", f"description exceeds {MAX_DESCRIPTION_LENGTH} chars"
        )
        return jsonify(
            {"error": f"description must be {MAX_DESCRIPTION_LENGTH} characters or fewer"}
        ), 400

    area_raw = data["area"].strip()
    if len(area_raw) > MAX_AREA_LENGTH:
        log_security_event("REJECTED_INPUT", f"area exceeds {MAX_AREA_LENGTH} chars")
        return jsonify(
            {"error": f"area must be {MAX_AREA_LENGTH} characters or fewer"}
        ), 400

    # US19 AC3: Encrypt sensitive data at rest.
    record = SupportRequest(
        description=app.encrypt_field(desc_raw),
        category=cat_clean,
        area=sanitize_input(area_raw),
        priority=priority_clean,
        status=status_clean,
        requester_name=app.encrypt_field(requester_name),
    )
    db.session.add(record)
    try:
        # The INSERT serialises matching for concurrent submissions.
        db.session.flush()
        _flag_duplicates(record)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return jsonify(_serialize_request(record)), 201


# ---------------------------------------------------------------------------
# UPDATE — PATCH only the fields supplied in the request (staff-only).
# ---------------------------------------------------------------------------
@bp.route("/<int:request_id>", methods=["PATCH"])
@require_staff("staff", "supervisor")
def update_request(request_id):
    record = db.session.get(SupportRequest, request_id)
    if record is None:
        return jsonify({"error": "Request not found"}), 404
    if record.merged_into_id is not None:
        return jsonify({"error": "Use the active canonical request"}), 409

    data = request.get_json(silent=True)
    allowed_fields = ("description", "category", "area", "priority", "status")
    if not isinstance(data, dict) or not data:
        return jsonify({"error": "Send fields to update as JSON"}), 400

    # Phase 1 — validate ALL fields before mutating anything.
    cleaned_values = {}
    for field_name, value in data.items():
        if field_name not in allowed_fields:
            log_security_event("REJECTED_INPUT", f"Invalid update field: {field_name}")
            return jsonify({"error": f"Cannot update {field_name}"}), 400

        # Enum fields use the shared mapping (DRY — Issue #4).
        if field_name in ENUM_FIELDS:
            cleaned, err = validate_enum(value, field_name, ENUM_FIELDS[field_name])
            if err:
                log_security_event("REJECTED_INPUT", f"Invalid {field_name} value")
                return jsonify({"error": err}), 400
            cleaned_values[field_name] = cleaned

        elif field_name == "description":
            desc_raw = value.strip() if isinstance(value, str) else value
            if not isinstance(desc_raw, str) or not desc_raw:
                log_security_event("REJECTED_INPUT", "Empty description")
                return jsonify({"error": "description is required"}), 400
            if len(desc_raw) > MAX_DESCRIPTION_LENGTH:
                log_security_event(
                    "REJECTED_INPUT", f"description exceeds {MAX_DESCRIPTION_LENGTH} chars"
                )
                return jsonify(
                    {"error": f"description must be {MAX_DESCRIPTION_LENGTH} characters or fewer"}
                ), 400
            cleaned_values[field_name] = app.encrypt_field(desc_raw)

        elif field_name == "area":
            area_raw = value.strip() if isinstance(value, str) else value
            if not isinstance(area_raw, str) or not area_raw:
                log_security_event("REJECTED_INPUT", "Empty area")
                return jsonify({"error": "area is required"}), 400
            if len(area_raw) > MAX_AREA_LENGTH:
                log_security_event(
                    "REJECTED_INPUT", f"area exceeds {MAX_AREA_LENGTH} chars"
                )
                return jsonify(
                    {"error": f"area must be {MAX_AREA_LENGTH} characters or fewer"}
                ), 400
            cleaned_values[field_name] = sanitize_input(area_raw)

    # Phase 2: apply all validated changes in a single UPDATE.
    now = app.datetime.now(timezone.utc)
    cleaned_values["updated_at"] = now
    if cleaned_values.get("status") == "in progress":
        # Test the previous status and timestamp in the same write that
        # changes status. A concurrent or repeated PATCH cannot overwrite a
        # recorded first start.
        cleaned_values["first_started_at"] = case(
            (
                (SupportRequest.status == "new")
                & SupportRequest.first_started_at.is_(None),
                literal(now, type_=SupportRequest.first_started_at.type),
            ),
            else_=SupportRequest.first_started_at,
        )

    # US06: Record the authorised staff action.
    audit = AuditLog(
        staff_user_id=g.current_staff.id,
        action="update",
        resource_type="support_request",
        resource_id=record.id,
    )

    # Save the request update and audit record together.
    try:
        result = db.session.execute(
            update(SupportRequest)
            .where(SupportRequest.id == request_id, SupportRequest.merged_into_id.is_(None))
            .values(**cleaned_values)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 0:
            return _duplicate_error("Request is no longer active")
        if "area" in cleaned_values or "category" in cleaned_values:
            db.session.refresh(record)
            _flag_duplicates(record)
        db.session.add(audit)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return jsonify(_serialize_request(record))


# ---------------------------------------------------------------------------
# DELETE — remove a request (staff-only).
# ---------------------------------------------------------------------------
@bp.route("/<int:request_id>", methods=["DELETE"])
@require_staff("staff", "supervisor")
def delete_request(request_id):
    record = db.session.get(SupportRequest, request_id)
    if record is None:
        return jsonify({"error": "Request not found"}), 404

    if not _lock_active_request(request_id):
        return _duplicate_error("Merged originals are retained")
    if db.session.scalar(db.select(DuplicateFlag.id).where(
        or_(DuplicateFlag.left_id == request_id, DuplicateFlag.right_id == request_id)
    ).limit(1)) is not None:
        return _duplicate_error("Requests with duplicate review history are retained")

    # Preserve the request ID before deletion
    deleted_request_id = record.id

    # Triage drafts are not retained after delete. Leaving them behind lets
    # SQLite reuse the request id and attach an old draft to a new request.
    for draft in db.session.scalars(
        db.select(TriageDraft).where(TriageDraft.request_id == deleted_request_id)
    ).all():
        db.session.delete(draft)

    # Release confirmed bookings back to centre capacity, then remove them so
    # deletes do not leave orphan allocations.
    bookings = db.session.scalars(
        db.select(Booking).where(Booking.request_id == deleted_request_id)
    ).all()
    for booking in bookings:
        if (booking.status or "").lower() == "confirmed":
            released = db.session.execute(
                update(CoolingCentre)
                .where(
                    CoolingCentre.id == booking.centre_id,
                    CoolingCentre.spaces_available >= 0,
                    CoolingCentre.spaces_available + booking.spaces_required
                    <= CoolingCentre.capacity,
                )
                .values(
                    spaces_available=(
                        CoolingCentre.spaces_available + booking.spaces_required
                    )
                )
            )
            if released.rowcount != 1:
                db.session.rollback()
                return jsonify({
                    "error": "Centre capacity is inconsistent. Request was not deleted"
                }), 409
        db.session.delete(booking)

    # Delete the support request
    db.session.delete(record)

    # US06: Record which staff member performed the deletion
    audit = AuditLog(
        staff_user_id=g.current_staff.id,
        action="delete",
        resource_type="support_request",
        resource_id=deleted_request_id,
    )

    db.session.add(audit)
    db.session.commit()

    return "", 204  # Success: no response body.
