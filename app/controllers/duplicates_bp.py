"""Staff duplicate review, preserved submission history and allocation release."""

import hashlib
import json
import unicodedata
from datetime import datetime, timezone
from functools import wraps

import app
from flask import Blueprint, g, jsonify, request
from sqlalchemy import inspect, literal_column, or_, update

from app.database import db
from app.models import AuditLog, Booking, CoolingCentre, DuplicateFlag, SupportRequest, TriageDraft
from app.models.support_request import _lock_active_request
from app.utils.auth import require_staff

bp = Blueprint("duplicates", __name__)


DUPLICATE_JUSTIFICATION = "Same normalised requester name, area and request category."


def _normalise_match(value):
    return " ".join(unicodedata.normalize("NFC", value or "").casefold().split())


def _duplicate_key(record):
    return (
        _normalise_match(app.decrypt_field(record.requester_name)),
        _normalise_match(record.area),
        _normalise_match(record.category),
    )


def _matchable(key):
    name, area, category = key
    return (
        bool(category) and name != "[encrypted]"
        and any(char.isalnum() for char in name) and any(char.isalnum() for char in area)
    )


def _flag_duplicates(record):
    # Legacy values may differ in case or whitespace. Use the same normalised
    # key for existing rows and incoming requests rather than raw SQL equality.
    key = _duplicate_key(record)
    if not _matchable(key):
        return
    candidates = db.session.scalars(
        db.select(SupportRequest).where(
            SupportRequest.id != record.id, SupportRequest.merged_into_id.is_(None),
            SupportRequest.requester_name.is_not(None),
        )
    ).all()
    for candidate in candidates:
        if _duplicate_key(candidate) != key:
            continue
        left_id, right_id = sorted((record.id, candidate.id))
        existing = db.session.scalar(
            db.select(DuplicateFlag.id).where(
                DuplicateFlag.left_id == left_id, DuplicateFlag.right_id == right_id
            )
        )
        if existing is None:
            db.session.add(DuplicateFlag(
                left_id=left_id, right_id=right_id, justification=DUPLICATE_JUSTIFICATION,
            ))


def _duplicate_error(message, status=409):
    db.session.rollback()
    return jsonify({"error": message}), status


def _duplicate_audit(action, resource_type, resource_id):
    db.session.add(AuditLog(
        action=action, resource_type=resource_type, resource_id=resource_id,
        staff_user_id=g.current_staff.id,
    ))


def _rollback_duplicate_errors(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        except Exception:
            db.session.rollback()
            raise
    return wrapped


def _request_group(root):
    return [root, *db.session.scalars(
        db.select(SupportRequest).where(SupportRequest.merged_into_id == root.id)
        .order_by(SupportRequest.id)
    ).all()]


def _private_request_fields(record):
    return {
        **record.to_dict(include_first_started_at=True),
        "requester_name": app.decrypt_field(record.requester_name),
    }


def _original_request_fields(record):
    if record.original_at_merge is None:
        return None
    try:
        return json.loads(app.decrypt_field(record.original_at_merge))
    except (ValueError, TypeError):
        return None


def _private_request_history(group):
    ids = [row.id for row in group]
    bookings = {request_id: [] for request_id in ids}
    drafts = {request_id: [] for request_id in ids}
    for booking in db.session.scalars(
        db.select(Booking).where(Booking.request_id.in_(ids)).order_by(Booking.id)
    ):
        bookings[booking.request_id].append({
            **booking.to_dict(), "cancellation_reason": app.decrypt_field(booking.cancellation_reason),
        })
    for draft in db.session.scalars(
        db.select(TriageDraft).where(TriageDraft.request_id.in_(ids)).order_by(TriageDraft.id)
    ):
        drafts[draft.request_id].append(draft.to_dict())
    return [{
        **_private_request_fields(row),
        "original_at_merge": _original_request_fields(row),
        "bookings": bookings[row.id], "triage_drafts": drafts[row.id],
    } for row in group]


def _matching_roots(flag):
    left = db.session.get(SupportRequest, flag.left_id)
    right = db.session.get(SupportRequest, flag.right_id)
    if not left or not right or left.merged_into_id is not None or right.merged_into_id is not None:
        return None
    key = _duplicate_key(left)
    return (left, right) if _matchable(key) and key == _duplicate_key(right) else None


def _review_snapshot(roots):
    histories = [_private_request_history(_request_group(root)) for root in roots]
    token = hashlib.sha256(json.dumps(histories, sort_keys=True).encode()).hexdigest()
    return [dict(root, originals=originals) for root, *originals in histories], token


def _flag_payload(flag):
    return {
        "id": flag.id, "request_ids": [flag.left_id, flag.right_id],
        "justification": flag.justification,
        "matched_fields": ["requester_name", "area", "category"],
        "decision": flag.decision, "reason": app.decrypt_field(flag.reason),
        "canonical_id": flag.canonical_id, "created_at": flag.created_at.isoformat(),
        "decided_at": flag.decided_at.isoformat() if flag.decided_at else None,
        "decided_by_staff_id": flag.decided_by_staff_id,
    }


def _private_json(data):
    response = jsonify(data)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/api/duplicate-flags")
@require_staff("staff", "supervisor")
def list_duplicate_flags():
    flags = db.session.scalars(
        db.select(DuplicateFlag).where(DuplicateFlag.decision == "pending").order_by(DuplicateFlag.id)
    )
    reviews = []
    for flag in flags:
        roots = _matching_roots(flag)
        if roots:
            requests_data, token = _review_snapshot(roots)
            reviews.append({**_flag_payload(flag), "requests": requests_data, "review_token": token})
    return _private_json(reviews)


@bp.get("/api/duplicate-flags/<int:flag_id>")
@require_staff("staff", "supervisor")
def get_duplicate_flag(flag_id):
    flag = db.session.get(DuplicateFlag, flag_id)
    if flag is None:
        return jsonify({"error": "Duplicate flag not found"}), 404
    return _private_json(_flag_payload(flag))


def _merge_request_groups(flag, source, target):
    source_ids = [row.id for row in _request_group(source)]
    target_ids = [row.id for row in _request_group(target)]
    rejected = db.session.scalar(db.select(DuplicateFlag.id).where(
        DuplicateFlag.decision == "rejected",
        or_(
            DuplicateFlag.left_id.in_(source_ids) & DuplicateFlag.right_id.in_(target_ids),
            DuplicateFlag.left_id.in_(target_ids) & DuplicateFlag.right_id.in_(source_ids),
        ),
    ).limit(1))
    if rejected is not None:
        return False
    if target.original_at_merge is None:
        # The canonical request is still editable. Keep its pre-merge fields as well.
        target.original_at_merge = app.encrypt_field(json.dumps(_private_request_fields(target)))
    db.session.execute(update(SupportRequest).where(SupportRequest.id.in_(source_ids))
                       .values(merged_into_id=target.id))
    db.session.execute(update(DuplicateFlag).where(
        DuplicateFlag.id != flag.id, DuplicateFlag.decision == "pending",
        or_(DuplicateFlag.left_id.in_(source_ids), DuplicateFlag.right_id.in_(source_ids)),
    ).values(decision="superseded"))
    return True


def _private_text(value, limit):
    if isinstance(value, str):
        value = value.strip()
        if 1 <= len(value) <= limit and all(unicodedata.category(char) != "Cs" for char in value):
            return value
    return None


def _valid_requester_name(value):
    name = _private_text(value, 120)
    if name and any(char.isalnum() for char in name) and not any(
        unicodedata.category(char) == "Cc" for char in name
    ):
        return name
    return None


@bp.post("/api/duplicate-flags/<int:flag_id>/<any(accept,reject):action>")
@require_staff("staff", "supervisor")
@_rollback_duplicate_errors
def decide_duplicate_flag(flag_id, action):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Send a JSON object"}), 400
    # Acquire the writer before reading either the flag or its request groups.
    db.session.execute(update(DuplicateFlag).where(DuplicateFlag.id == flag_id)
                       .values(decision=DuplicateFlag.decision))
    flag = db.session.get(DuplicateFlag, flag_id)
    if flag is None:
        return _duplicate_error("Duplicate flag not found", 404)
    if flag.decision != "pending":
        return _duplicate_error("Duplicate flag has already been resolved")
    roots = _matching_roots(flag)
    if not roots:
        return _duplicate_error("These requests no longer match")

    if action == "reject":
        reason = _private_text(data.get("reason"), 500)
        if reason is None:
            return _duplicate_error("Enter a rejection reason of 1 to 500 characters", 400)
        flag.reason = app.encrypt_field(reason)
        flag.decision = "rejected"
    else:
        canonical_id = data.get("canonical_id")
        if type(canonical_id) is not int or canonical_id not in (flag.left_id, flag.right_id):
            return _duplicate_error("Select one of the two requests to keep active", 400)
        _, token = _review_snapshot(roots)
        if data.get("review_token") != token:
            return _duplicate_error("Request details changed. Review the latest comparison before merging")
        target, source = roots if canonical_id == flag.left_id else roots[::-1]
        if not _merge_request_groups(flag, source, target):
            return _duplicate_error("A staff member previously rejected a match between these groups")
        flag.canonical_id = target.id
        flag.decision = "accepted"

    flag.decided_at = datetime.now(timezone.utc)
    flag.decided_by_staff_id = g.current_staff.id
    _duplicate_audit(f"duplicate_{flag.decision}", "duplicate_flag", flag.id)
    db.session.commit()
    return _private_json(_flag_payload(flag))


def _reserved_booking_ids(request_ids):
    # seed_data.py inserts demo bookings without decrementing availability.
    columns = {column["name"] for column in inspect(db.session.connection()).get_columns("booking")}
    query = db.select(Booking.id).where(
        Booking.request_id.in_(request_ids), Booking.status == "confirmed", Booking.spaces_required > 0,
    )
    if "seeded" in columns:
        query = query.where(or_(literal_column("seeded").is_(None), literal_column("seeded") == 0))
    return set(db.session.scalars(query))


@bp.get("/api/requests/<int:request_id>/duplicate-history")
@require_staff("staff", "supervisor")
def duplicate_history(request_id):
    record = db.session.get(SupportRequest, request_id)
    if record is None:
        return jsonify({"error": "Request not found"}), 404
    root = record if record.merged_into_id is None else db.session.get(SupportRequest, record.merged_into_id)
    if root is None:
        return jsonify({"error": "Canonical request not found"}), 404
    if root.merged_into_id is not None:
        return jsonify({"error": "Canonical request link is invalid"}), 409
    history = _private_request_history(_request_group(root))
    reserved = _reserved_booking_ids([row["id"] for row in history]) if len(history) > 1 else set()
    for row in history:
        for booking in row["bookings"]:
            booking["can_release"] = len(reserved) > 1 and booking["id"] in reserved
    return _private_json({
        "canonical_id": root.id, "requests": history,
        "can_release_booking": len(reserved) > 1,
    })


@bp.post("/api/requests/<int:request_id>/duplicate-history/bookings/<int:booking_id>/cancel")
@require_staff("staff", "supervisor")
@_rollback_duplicate_errors
def cancel_duplicate_booking(request_id, booking_id):
    data = request.get_json(silent=True)
    reason = _private_text(data.get("reason"), 500) if isinstance(data, dict) else None
    if reason is None:
        return jsonify({"error": "Enter a cancellation reason of 1 to 500 characters"}), 400
    if not _lock_active_request(request_id):
        return _duplicate_error("Select the active canonical request")
    root = db.session.get(SupportRequest, request_id)
    group = _request_group(root)
    booking = db.session.get(Booking, booking_id)
    group_ids = {row.id for row in group}
    if len(group_ids) < 2 or booking is None or booking.request_id not in group_ids:
        return _duplicate_error("Booking is not part of this merged request", 404)
    reserved = _reserved_booking_ids(group_ids)
    if booking.id not in reserved:
        return _duplicate_error("Booking does not have a confirmed allocation")
    if len(reserved) == 1:
        return _duplicate_error("The last confirmed booking cannot be cancelled as redundant")
    released = db.session.execute(update(CoolingCentre).where(
        CoolingCentre.id == booking.centre_id,
        CoolingCentre.spaces_available >= 0,
        CoolingCentre.spaces_available + booking.spaces_required <= CoolingCentre.capacity,
    ).values(spaces_available=CoolingCentre.spaces_available + booking.spaces_required))
    if released.rowcount != 1:
        return _duplicate_error("Centre capacity is inconsistent. No allocation was released")
    booking.status = "cancelled"
    booking.cancellation_reason = app.encrypt_field(reason)
    _duplicate_audit("duplicate_booking_cancelled", "booking", booking.id)
    db.session.commit()
    return _private_json(booking.to_dict())
