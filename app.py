"""Heat Shield – COM6402 Sprint 1 starter (ONE FILE).

Learning focus: Flask routes, JSON, SQLAlchemy and simple CRUD.
Support Requests, Cooling Centres and Bookings (US04c happy path).

Install (in a virtual environment):
    python -m pip install flask flask-sqlalchemy
Run:
    python app.py
Try:
    http://127.0.0.1:5000/api/health
    http://127.0.0.1:5000/api/requests
    http://127.0.0.1:5000/api/centres
    http://127.0.0.1:5000/api/bookings

This is a teaching prototype, not a production-ready application.
US06 provides Bearer-token authentication and role-based access control
for protected write operations, with audit logging of successful changes.
Some endpoints remain public. Run locally using fictional data only.

US19 adds security testing: input sanitisation, generic error messages,
encryption at rest (configurable via HEATSHIELD_ENCRYPTION_KEY), and
security event logging for failed auth, rejected inputs, and access denials.
"""

import hashlib
import html
import json
import logging
import os
import secrets
import unicodedata
from datetime import datetime, timezone
from functools import wraps

from flask import Flask, g, jsonify, request
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import case, inspect, literal, literal_column, or_, update
from sqlalchemy.types import String, TypeDecorator

from llm_adapter import get_adapter
from triage import generate_triage_draft

# US19: Security configuration and logging setup.
logging.basicConfig(level=logging.INFO)
security_logger = logging.getLogger("heatshield.security")
security_handler = logging.FileHandler("security_events.log")
security_handler.setFormatter(
    logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
)
security_logger.addHandler(security_handler)
security_logger.setLevel(logging.INFO)


def log_security_event(event_type, details="", ip_address=None):
    """Log a security-relevant event for audit purposes (US19 AC4).

    Writes to the file logger AND persists a row in SecurityAuditLog so that
    both mechanisms are available at rest.
    """
    if ip_address is None:
        ip_address = request.remote_addr if request else "unknown"
    message = f"[{event_type}] IP={ip_address} {details}"
    security_logger.warning(message)

    # Persist to the database audit table so rows survive a log-rotation.
    try:
        row = SecurityAuditLog(
            event_type=event_type,
            ip_address=ip_address,
            details=details,
            timestamp=datetime.now(timezone.utc),
        )
        db.session.add(row)
        db.session.commit()
    except Exception:
        # If the DB is unavailable fall back to file-only logging.
        db.session.rollback()


def sanitize_input(value):
    """Sanitise user input for XSS/injection prevention (US19 AC1).

    Returns a cleaned copy (trim). Does not HTML-escape: JSON APIs return
    plain text, and the Django dashboard escapes once at template render.
    """
    if isinstance(value, str):
        return value.strip()
    return value


def encode_for_output(value):
    """Pass-through for API JSON fields (US19 AC1 / Sprint 2 hardening).

    Previously HTML-escaped here, which double-encoded with Django autoescape
    and broke display/search for characters like ``&`` and ``'``. JSON clients
    receive raw Unicode; HTML views must escape at render time.
    """
    return value


# US19 AC3: Encryption at rest for sensitive data.
_ENCRYPTION_KEY = os.environ.get("HEATSHIELD_ENCRYPTION_KEY", None)

if _ENCRYPTION_KEY is not None:
    from cryptography.fernet import Fernet
    _fernet = Fernet(_ENCRYPTION_KEY.encode())

    def encrypt_field(plaintext):
        """Encrypt a string field before storing in the database."""
        if plaintext is None:
            return None
        return _fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt_field(ciphertext):
        """Decrypt an encrypted field after reading from the database."""
        if ciphertext is None:
            return None
        try:
            return _fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except Exception:
            # Decryption failed — return raw value to avoid leaking errors.
            return "[encrypted]"
else:
    # No encryption key configured; store data as-is (development mode).
    def encrypt_field(plaintext):
        """No-op when no encryption key is set."""
        return plaintext

    def decrypt_field(ciphertext):
        """No-op when no encryption key is set."""
        return ciphertext

# 1. Set up Flask and the SQLite database.
app = Flask(__name__)
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///heatshield.db"
db = SQLAlchemy(app)


# Allowed values for enumerated fields (US04a validation).
ALLOWED_PRIORITIES = ("low", "medium", "high", "critical")
ALLOWED_STATUSES = ("new", "in progress", "completed")
ALLOWED_CATEGORIES = ("welfare", "cooling", "practical-assistance", "medical")


# Field length limits (mirrors model columns for client-side validation).
MAX_DESCRIPTION_LENGTH = 500
MAX_AREA_LENGTH = 80
# US13: keep LLM prompts bounded (fictional case text only).
MAX_LLM_PROMPT_LENGTH = 2000

# Mapping of enum fields to their allowed values — single source of truth.
ENUM_FIELDS = {
    "category": ALLOWED_CATEGORIES,
    "priority": ALLOWED_PRIORITIES,
    "status": ALLOWED_STATUSES,
}


# 2. MODELS: Python classes representing database tables.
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
        raw_description = decrypt_field(self.description)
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


class CoolingCentre(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    area = db.Column(db.String(80), nullable=False)
    capacity = db.Column(db.Integer, nullable=False)
    spaces_available = db.Column(db.Integer, nullable=False)
    opening_hours = db.Column(db.String(80), nullable=False, default="")
    status = db.Column(db.String(20), nullable=False, default="open")

    def to_dict(self):
        return {
            "id": self.id,
            "name": encode_for_output(self.name),
            "area": encode_for_output(self.area),
            "capacity": self.capacity,
            "spaces_available": self.spaces_available,
            "opening_hours": self.opening_hours,
            "status": self.status,
        }


class Booking(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("support_request.id"), nullable=False)
    centre_id = db.Column(db.Integer, db.ForeignKey("cooling_centre.id"), nullable=False)
    booking_date = db.Column(db.String(20), nullable=False)
    booking_time = db.Column(db.String(20), nullable=False)
    spaces_required = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="confirmed")
    cancellation_reason = db.Column(db.Text, nullable=True)

    def to_dict(self):
        return {
            "id": self.id,
            "request_id": self.request_id,
            "centre_id": self.centre_id,
            "booking_date": self.booking_date,
            "booking_time": self.booking_time,
            "spaces_required": self.spaces_required,
            "status": self.status,
        }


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


# US06 - Staff identity and audit models
class StaffUser(db.Model):
    """Store staff identities and their access roles."""

    id = db.Column(db.Integer, primary_key=True)

    username = db.Column(
        db.String(80),
        unique=True,
        nullable=False
    )

    role = db.Column(
        db.String(20),
        nullable=False,
        default="staff"
    )

    token_hash = db.Column(
        db.String(64),
        unique=True,
        nullable=False
    )

    is_active = db.Column(
        db.Boolean,
        nullable=False,
        default=True
    )


class AuditLog(db.Model):
    """Record successful actions performed by staff."""

    id = db.Column(db.Integer, primary_key=True)

    staff_user_id = db.Column(
        db.Integer,
        db.ForeignKey("staff_user.id"),
        nullable=False
    )

    action = db.Column(
        db.String(100),
        nullable=False
    )

    resource_type = db.Column(
        db.String(50),
        nullable=False
    )

    resource_id = db.Column(
        db.Integer,
        nullable=False
    )

    timestamp = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc)
    )

    def to_dict(self):
        return {
            "id": self.id,
            "staff_user_id": self.staff_user_id,
            "action": self.action,
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "timestamp": self.timestamp.isoformat()
        }


# US19: Security audit log for failed auth, rejected inputs, access denials.
class SecurityAuditLog(db.Model):
    """Record security-relevant events for audit purposes (US19 AC4)."""

    id = db.Column(db.Integer, primary_key=True)

    event_type = db.Column(
        db.String(50),
        nullable=False
    )

    ip_address = db.Column(
        db.String(45),
        nullable=True
    )

    details = db.Column(
        db.Text,
        nullable=True
    )

    timestamp = db.Column(db.DateTime(timezone=True), nullable=False)


# US08b – AI triage drafts stored separately from confirmed requests/bookings.
class TriageDraft(db.Model):
    """Persisted AI triage suggestion that never auto-applies to live records."""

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
    # pending_review | rejected | abandoned — never "applied" in US08b.
    status = db.Column(db.String(20), nullable=False, default="pending_review")
    applied = db.Column(db.Boolean, nullable=False, default=False)
    provider = db.Column(db.String(40), nullable=True)
    mode = db.Column(db.String(20), nullable=True)
    model = db.Column(db.String(80), nullable=True)
    simulated = db.Column(db.Boolean, nullable=False, default=True)
    is_live = db.Column(db.Boolean, nullable=False, default=False)
    generation_path = db.Column(db.String(60), nullable=True)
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
            "draft": True,
            "status": self.status,
            "applied": bool(self.applied),
            "provider": self.provider,
            "mode": self.mode,
            "model": self.model,
            "simulated": bool(self.simulated),
            "is_live": bool(self.is_live),
            "generation_path": self.generation_path,
            "created_at": str(self.created_at),
            "updated_at": str(self.updated_at),
        }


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


def _persist_triage_draft(request_id, suggestion):
    """Store a generated suggestion as an isolated draft row."""
    if not _lock_active_request(request_id):
        db.session.rollback()
        return None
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
            ~db.select(SupportRequest.id).where(
                SupportRequest.id == TriageDraft.request_id,
                SupportRequest.merged_into_id.is_not(None),
            ).exists(),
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


# US06 - Staff authentication and authorisation

def require_staff(*allowed_roles):
    """Restrict an endpoint to authenticated, authorised staff."""

    def decorator(view_function):
        @wraps(view_function)
        def wrapper(*args, **kwargs):

            # Read the Bearer token from the request header
            authorization = request.headers.get("Authorization", "")
            parts = authorization.split()

            if (
                len(parts) != 2
                or parts[0].lower() != "bearer"
                or not parts[1]
            ):
                # US19 AC4: Log failed authentication attempts.
                log_security_event(
                    "AUTH_FAILED",
                    "Missing or malformed Bearer token",
                )
                return jsonify({
                    "error": "Authentication required"
                }), 401

            # Hash the supplied token before database lookup
            token_hash = hashlib.sha256(
                parts[1].encode("utf-8")
            ).hexdigest()

            staff = db.session.scalar(
                db.select(StaffUser).where(
                    StaffUser.token_hash == token_hash
                )
            )

            # Reject unknown or inactive staff accounts
            if staff is None or not staff.is_active:
                # US19 AC4: Log failed authentication attempts.
                log_security_event(
                    "AUTH_FAILED",
                    f"Invalid or inactive credentials (token hash={token_hash[:8]}...)",
                )
                return jsonify({
                    "error": "Invalid or inactive credentials"
                }), 401

            # Check whether the staff role is authorised
            if staff.role not in allowed_roles:
                # US19 AC4: Log access denied events.
                log_security_event(
                    "ACCESS_DENIED",
                    f"Insufficient permissions for role={staff.role}",
                )
                return jsonify({
                    "error": "Insufficient permissions"
                }), 403

            # Make the authenticated identity available to the route
            g.current_staff = staff

            return view_function(*args, **kwargs)

        return wrapper

    return decorator


# US19 AC2/AC4: Supervisor-only access for sensitive operations.
def require_supervisor(view_function):
    """Restrict an endpoint to supervisor role only (US19 AC2/AC4)."""
    return require_staff("supervisor")(view_function)


def generate_staff_token():
    """Generate a cryptographically secure staff access token."""
    return secrets.token_urlsafe(32)


def provision_staff(username, role="staff"):
    """Provision a staff account without exposing a public registration API."""

    # Validate the username
    if not isinstance(username, str) or not username.strip():
        raise ValueError("A valid username is required")

    username = username.strip()

    if len(username) > 80:
        raise ValueError("Username must not exceed 80 characters")

    # Restrict accounts to approved roles
    if role not in ("staff", "supervisor"):
        raise ValueError("Invalid staff role")

    # Prevent duplicate staff accounts
    existing_staff = db.session.scalar(
        db.select(StaffUser).where(
            StaffUser.username == username
        )
    )

    if existing_staff is not None:
        raise ValueError("Staff username already exists")

    # Generate a cryptographically secure access token
    token = generate_staff_token()

    # Store only the token hash
    token_hash = hashlib.sha256(
        token.encode("utf-8")
    ).hexdigest()

    staff = StaffUser(
        username=username,
        role=role,
        token_hash=token_hash,
        is_active=True
    )

    db.session.add(staff)
    db.session.commit()

    # Return the token once to the trusted provisioning caller
    return token



# 3. HEALTH CHECK: a simple way to check whether Flask is running.
@app.get("/api/health")
def health():
    return jsonify({"status": "ok"})


def _serialize_request(record):
    return record.to_dict(
        include_first_started_at=request.args.get("include") == "first_started_at"
    )


DUPLICATE_JUSTIFICATION = "Same normalised requester name, area and request category."


def _normalise_match(value):
    return " ".join(unicodedata.normalize("NFC", value or "").casefold().split())


def _duplicate_key(record):
    return (
        _normalise_match(decrypt_field(record.requester_name)),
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
    key = _duplicate_key(record)
    if not _matchable(key):
        return
    candidates = db.session.scalars(
        db.select(SupportRequest).where(
            SupportRequest.id != record.id, SupportRequest.merged_into_id.is_(None),
            SupportRequest.requester_name.is_not(None), SupportRequest.category == record.category,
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


def _lock_active_request(request_id):
    """Acquire SQLite's write lock and verify the request is still active."""
    return db.session.execute(
        update(SupportRequest).where(
            SupportRequest.id == request_id, SupportRequest.merged_into_id.is_(None)
        ).values(merged_into_id=SupportRequest.merged_into_id)
        .execution_options(synchronize_session=False)
    ).rowcount == 1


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
        "requester_name": decrypt_field(record.requester_name),
    }


def _original_request_fields(record):
    if record.original_at_merge is None:
        return None
    try:
        return json.loads(decrypt_field(record.original_at_merge))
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
            **booking.to_dict(), "cancellation_reason": decrypt_field(booking.cancellation_reason),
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
        "decision": flag.decision, "reason": decrypt_field(flag.reason),
        "canonical_id": flag.canonical_id, "created_at": flag.created_at.isoformat(),
        "decided_at": flag.decided_at.isoformat() if flag.decided_at else None,
        "decided_by_staff_id": flag.decided_by_staff_id,
    }


def _private_json(data):
    response = jsonify(data)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/duplicate-flags")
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


@app.get("/api/duplicate-flags/<int:flag_id>")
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
        target.original_at_merge = encrypt_field(json.dumps(_private_request_fields(target)))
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


@app.post("/api/duplicate-flags/<int:flag_id>/<any(accept,reject):action>")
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
        flag.reason = encrypt_field(reason)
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


@app.get("/api/requests/<int:request_id>/duplicate-history")
@require_staff("staff", "supervisor")
def duplicate_history(request_id):
    record = db.session.get(SupportRequest, request_id)
    if record is None:
        return jsonify({"error": "Request not found"}), 404
    root = record if record.merged_into_id is None else db.session.get(SupportRequest, record.merged_into_id)
    if root is None:
        return jsonify({"error": "Canonical request not found"}), 404
    history = _private_request_history(_request_group(root))
    reserved = _reserved_booking_ids([row["id"] for row in history]) if len(history) > 1 else set()
    for row in history:
        for booking in row["bookings"]:
            booking["can_release"] = len(reserved) > 1 and booking["id"] in reserved
    return _private_json({
        "canonical_id": root.id, "requests": history,
        "can_release_booking": len(reserved) > 1,
    })


@app.post("/api/requests/<int:request_id>/duplicate-history/bookings/<int:booking_id>/cancel")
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
    booking.cancellation_reason = encrypt_field(reason)
    _duplicate_audit("duplicate_booking_cancelled", "booking", booking.id)
    db.session.commit()
    return _private_json(booking.to_dict())


# 4. READ: all requests, optionally filtered by a known field.
@app.get("/api/requests")
def list_requests():
    query = db.select(SupportRequest).where(SupportRequest.merged_into_id.is_(None))

    # Example: GET /api/requests?status=new&area=Bolton
    for field in ("category", "area", "priority", "status"):
        value = request.args.get(field)
        if value:
            # Area filter is case-insensitive (records stored as-is).
            if field == "area":
                query = query.where(
                    db.func.lower(getattr(SupportRequest, field)) == value.lower()
                )
            else:
                query = query.where(getattr(SupportRequest, field) == value)

    records = db.session.scalars(query.order_by(SupportRequest.id)).all()
    return jsonify([_serialize_request(record) for record in records])


# 5. READ: one request by its ID, or return a 404 error.
@app.get("/api/requests/<int:request_id>")
def get_request(request_id):
    record = db.session.get(SupportRequest, request_id)
    if record is None:
        return jsonify({"error": "Request not found"}), 404
    return jsonify(_serialize_request(record))


# Helper: validate an enumerated field against its allowed values.
def _validate_enum(value, field_name, allowed):
    """Return (cleaned_value, error_msg)."""
    if not isinstance(value, str) or not value.strip():
        return None, f"{field_name} is required"
    cleaned = value.strip().lower()
    if cleaned not in allowed:
        return None, (f"{field_name} must be one of: " + ", ".join(sorted(allowed)))
    return cleaned, None


# 6. CREATE: receive JSON, check required fields, and save a new row.
@app.post("/api/requests")
def create_request():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Send a JSON object"}), 400
    if "first_started_at" in data:
        return jsonify({"error": "Cannot set first_started_at"}), 400
    if "merged_into_id" in data:
        return jsonify({"error": "Cannot set merged_into_id"}), 400
    requester_name = data.get("requester_name")
    if requester_name is not None:
        requester_name = _valid_requester_name(requester_name)
        if requester_name is None:
            return jsonify({"error": "requester_name must contain 1 to 120 characters, including a letter or number"}), 400

    # US04a: required fields must be present and non-empty.
    required = ("description", "category", "area")
    for field in required:
        val = data.get(field) if isinstance(data, dict) else None
        if not isinstance(val, str) or not val.strip():
            # US19 AC4: Log rejected input attempts.
            log_security_event("REJECTED_INPUT", f"Missing required field: {field}")
            return jsonify({"error": f"{field} is required"}), 400

    # Validate category against allowed values.
    cat_clean, err = _validate_enum(data["category"], "category", ALLOWED_CATEGORIES)
    if err:
        # US19 AC2: Generic error message (no system internals exposed).
        log_security_event("REJECTED_INPUT", f"Invalid category value")
        return jsonify({"error": err}), 400

    # Validate optional enumerated fields with sensible defaults.
    priority_raw = data.get("priority")
    status_raw = data.get("status")

    if isinstance(priority_raw, str) and priority_raw.strip():
        priority_clean, err = _validate_enum(
            priority_raw, "priority", ALLOWED_PRIORITIES
        )
        if err:
            log_security_event("REJECTED_INPUT", f"Invalid priority value")
            return jsonify({"error": err}), 400
    else:
        priority_clean = "medium"

    if isinstance(status_raw, str) and status_raw.strip():
        status_clean, err = _validate_enum(status_raw, "status", ALLOWED_STATUSES)
        if err:
            log_security_event("REJECTED_INPUT", f"Invalid status value")
            return jsonify({"error": err}), 400
    else:
        status_clean = "new"

    # Issue #2: enforce column length limits at the API boundary.
    desc_raw = data["description"].strip()
    if len(desc_raw) > MAX_DESCRIPTION_LENGTH:
        log_security_event("REJECTED_INPUT", f"description exceeds {MAX_DESCRIPTION_LENGTH} chars")
        return jsonify(
            {
                "error": f"description must be {MAX_DESCRIPTION_LENGTH} characters or fewer"
            }
        ), 400

    area_raw = data["area"].strip()
    if len(area_raw) > MAX_AREA_LENGTH:
        log_security_event("REJECTED_INPUT", f"area exceeds {MAX_AREA_LENGTH} chars")
        return jsonify(
            {"error": f"area must be {MAX_AREA_LENGTH} characters or fewer"}
        ), 400

    # US19 AC3: Encrypt sensitive data at rest (encrypt raw value first).
    # US19 AC1: Contextual output encoding applied in to_dict() — no pre-escaping.
    record = SupportRequest(
        description=encrypt_field(desc_raw),
        category=cat_clean,
        area=sanitize_input(area_raw),
        priority=priority_clean,
        status=status_clean,
        requester_name=encrypt_field(requester_name),
    )
    db.session.add(record)
    try:
        # The INSERT takes the writer lock before matching concurrent submissions.
        db.session.flush()
        _flag_duplicates(record)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return jsonify(_serialize_request(record)), 201


# 7. UPDATE: PATCH only the fields supplied in the request.
@app.patch("/api/requests/<int:request_id>")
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
            cleaned, err = _validate_enum(value, field_name, ENUM_FIELDS[field_name])
            if err:
                log_security_event("REJECTED_INPUT", f"Invalid {field_name} value")
                return jsonify({"error": err}), 400
            cleaned_values[field_name] = cleaned

        elif field_name == "description":
            desc_raw = value.strip() if isinstance(value, str) else value
            if not isinstance(desc_raw, str) or not desc_raw:
                log_security_event("REJECTED_INPUT", f"Empty description")
                return jsonify({"error": f"description is required"}), 400
            if len(desc_raw) > MAX_DESCRIPTION_LENGTH:
                log_security_event("REJECTED_INPUT", f"description exceeds {MAX_DESCRIPTION_LENGTH} chars")
                return jsonify(
                    {
                        "error": f"description must be {MAX_DESCRIPTION_LENGTH} characters or fewer"
                    }
                ), 400
            # US19 AC3: Encrypt raw value before storing.
            # US19 AC1: Contextual output encoding applied in to_dict().
            cleaned_values[field_name] = encrypt_field(desc_raw)

        elif field_name == "area":
            area_raw = value.strip() if isinstance(value, str) else value
            if not isinstance(area_raw, str) or not area_raw:
                log_security_event("REJECTED_INPUT", f"Empty area")
                return jsonify({"error": f"area is required"}), 400
            if len(area_raw) > MAX_AREA_LENGTH:
                log_security_event("REJECTED_INPUT", f"area exceeds {MAX_AREA_LENGTH} chars")
                return jsonify(
                    {"error": f"area must be {MAX_AREA_LENGTH} characters or fewer"}
                ), 400
            cleaned_values[field_name] = sanitize_input(area_raw)


    now = datetime.now(timezone.utc)
    cleaned_values["updated_at"] = now
    if cleaned_values.get("status") == "in progress":
        # Test the previous status and timestamp in the same write that changes status.
        # A concurrent or repeated PATCH cannot overwrite a recorded first start.
        cleaned_values["first_started_at"] = case(
            (
                (SupportRequest.status == "new") & SupportRequest.first_started_at.is_(None),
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



# 8. DELETE: included to illustrate CRUD; not necessarily appropriate
# for real support records, where cancellation/retention may be preferable.
@app.delete("/api/requests/<int:request_id>")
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

    # Delete the support request
    db.session.delete(record)

    # US06: Record which staff member performed the deletion
    audit = AuditLog(
        staff_user_id=g.current_staff.id,
        action="delete",
        resource_type="support_request",
        resource_id=deleted_request_id
    )

    db.session.add(audit)

    # Commit the deletion and audit record together
    db.session.commit()

    return "", 204
 # Success: no response body.


# 9. COOLING CENTRES: create and retrieve (needed to book spaces).
@app.post("/api/centres")
@require_staff("staff", "supervisor")
def create_centre():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Send a JSON object"}), 400

    for field in ("name", "area"):
        if not isinstance(data.get(field), str) or not data[field].strip():
            log_security_event("REJECTED_INPUT", f"Missing required centre field: {field}")
            return jsonify({"error": f"{field} is required"}), 400

    capacity = data.get("capacity")
    if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity < 1:
        log_security_event("REJECTED_INPUT", "Invalid centre capacity value")
        return jsonify({"error": "capacity must be a positive integer"}), 400

    opening_hours = data.get("opening_hours", "")
    if opening_hours is None:
        opening_hours = ""
    if not isinstance(opening_hours, str):
        log_security_event("REJECTED_INPUT", "Invalid centre opening_hours type")
        return jsonify({"error": "opening_hours must be text"}), 400

    status = data.get("status", "open")
    if not isinstance(status, str) or not status.strip():
        log_security_event("REJECTED_INPUT", "Empty centre status")
        return jsonify({"error": "status must be text"}), 400

    record = CoolingCentre(
        name=sanitize_input(data["name"].strip()),
        area=sanitize_input(data["area"].strip()),
        capacity=capacity,
        spaces_available=capacity,
        opening_hours=opening_hours.strip(),
        status=status.strip().lower(),
    )

    # Stage the cooling centre and obtain its database ID
    db.session.add(record)
    db.session.flush()

    # US06: Record the authorised staff action
    audit = AuditLog(
        staff_user_id=g.current_staff.id,
        action="create",
        resource_type="cooling_centre",
        resource_id=record.id
    )

    db.session.add(audit)

    # Commit the centre and audit record together
    db.session.commit()

    return jsonify(record.to_dict()), 201



@app.get("/api/centres")
def list_centres():
    records = db.session.scalars(
        db.select(CoolingCentre).order_by(CoolingCentre.id)
    ).all()
    return jsonify([record.to_dict() for record in records])


@app.get("/api/centres/<int:centre_id>")
def get_centre(centre_id):
    record = db.session.get(CoolingCentre, centre_id)
    if record is None:
        return jsonify({"error": "Centre not found"}), 404
    return jsonify(record.to_dict())


# 10. BOOKINGS (US04c happy path): reserve spaces and reduce availability.
@app.post("/api/bookings")
@require_staff("staff", "supervisor")
def create_booking():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Send a JSON object"}), 400

    request_id = data.get("request_id")
    centre_id = data.get("centre_id")
    if not isinstance(request_id, int) or isinstance(request_id, bool):
        log_security_event("REJECTED_INPUT", "Invalid request_id type")
        return jsonify({"error": "request_id is required"}), 400
    if not isinstance(centre_id, int) or isinstance(centre_id, bool):
        log_security_event("REJECTED_INPUT", "Invalid centre_id type")
        return jsonify({"error": "centre_id is required"}), 400

    for field in ("booking_date", "booking_time"):
        if not isinstance(data.get(field), str) or not data[field].strip():
            log_security_event("REJECTED_INPUT", f"Missing booking field: {field}")
            return jsonify({"error": f"{field} is required"}), 400

    spaces_required = data.get("spaces_required")
    if (
        not isinstance(spaces_required, int)
        or isinstance(spaces_required, bool)
        or spaces_required < 1
    ):
        log_security_event("REJECTED_INPUT", "Invalid spaces_required value")
        return jsonify({"error": "spaces_required must be a positive integer"}), 400

    support_request = db.session.get(SupportRequest, request_id)
    if support_request is None:
        # US19 AC2: Generic error — do not confirm whether the ID exists.
        log_security_event("REJECTED_INPUT", f"Booking for non-existent request_id={request_id}")
        return jsonify({"error": "Request not found"}), 404

    centre = db.session.get(CoolingCentre, centre_id)
    if centre is None:
        log_security_event("REJECTED_INPUT", f"Booking for non-existent centre_id={centre_id}")
        return jsonify({"error": "Centre not found"}), 404

    # Happy-path booking: centre must be open with enough remaining spaces.
    # US08d: Atomically check and reserve available capacity.
    # A conditional UPDATE prevents competing requests from
    # reserving the same remaining spaces.
    try:
        if not _lock_active_request(request_id):
            return _duplicate_error("Use the active canonical request")
        result = db.session.execute(
            update(CoolingCentre)
            .where(
                CoolingCentre.id == centre_id,
                db.func.lower(CoolingCentre.status) == "open",
                CoolingCentre.spaces_available >= spaces_required,
            )
            .values(
                spaces_available=(
                    CoolingCentre.spaces_available - spaces_required
                )
            )
        )

        if result.rowcount != 1:
            db.session.rollback()

            # Return an appropriate error without reserving spaces.
            db.session.refresh(centre)

            if centre.status.lower() != "open":
                return jsonify({"error": "Centre is closed"}), 409

            return jsonify({"error": "Not enough spaces available"}), 409

        booking = Booking(
            request_id=request_id,
            centre_id=centre_id,
            booking_date=data["booking_date"].strip(),
            booking_time=data["booking_time"].strip(),
            spaces_required=spaces_required,
            status="confirmed",
        )

                # Stage the booking and obtain its database ID.
        db.session.add(booking)
        db.session.flush()

        # US06: Record the authorised staff member who created the booking.
        audit = AuditLog(
            staff_user_id=g.current_staff.id,
            action="create",
            resource_type="booking",
            resource_id=booking.id,
        )
        db.session.add(audit)

        # US06 + US08d: Commit capacity, booking and audit atomically.
        db.session.commit()

        return jsonify(booking.to_dict()), 201

    except Exception:
        db.session.rollback()
        raise

@app.get("/api/bookings/<int:booking_id>")
def get_booking(booking_id):
    record = db.session.get(Booking, booking_id)
    if record is None:
        return jsonify({"error": "Booking not found"}), 404
    return jsonify(record.to_dict())


# US13 – LLM adapter status and generate (Sprint 1 attempt).
@app.get("/api/llm/status")
def llm_status():
    """Return non-secret LLM adapter configuration."""
    return jsonify(get_adapter().public_status())


@app.post("/api/llm/generate")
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
    if len(cleaned) > MAX_LLM_PROMPT_LENGTH:
        return jsonify({
            "error": (
                f"prompt must be {MAX_LLM_PROMPT_LENGTH} characters or fewer"
            )
        }), 400

    result = get_adapter().generate(cleaned)
    return jsonify(result)


# US08a/US08b – AI triage draft (staff review only; never auto-applies).
@app.post("/api/requests/<int:request_id>/triage")
@require_staff("staff", "supervisor")
def triage_support_request(request_id):
    """Generate an AI triage *draft* for a support request.

    Persists the suggestion in ``triage_draft`` (US08b isolation). Does not
    modify the stored support request or any bookings.
    """
    record = db.session.get(SupportRequest, request_id)
    if record is None:
        return jsonify({"error": "Support request not found"}), 404
    if record.merged_into_id is not None:
        return jsonify({"error": "Use the active canonical request"}), 409

    # Snapshot fields before triage so tests can prove nothing was applied.
    before = _snapshot_request(record)
    bookings_before = [
        _snapshot_booking(b)
        for b in db.session.scalars(
            db.select(Booking).where(Booking.request_id == request_id)
        ).all()
    ]

    draft_input = {
        "description": decrypt_field(record.description),
        "category": record.category,
        "area": decrypt_field(record.area),
        "priority": record.priority,
        "status": record.status,
    }
    suggestion = generate_triage_draft(draft_input)
    draft_row = _persist_triage_draft(request_id, suggestion)
    if draft_row is None:
        return _duplicate_error("Use the active canonical request")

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


@app.get("/api/requests/<int:request_id>/triage/drafts")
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


@app.get("/api/triage-drafts/<int:draft_id>")
@require_staff("staff", "supervisor")
def get_triage_draft(draft_id):
    """Fetch one isolated triage draft (US08b)."""
    draft = db.session.get(TriageDraft, draft_id)
    if draft is None:
        return jsonify({"error": "Triage draft not found"}), 404
    return jsonify(draft.to_dict())


@app.post("/api/triage-drafts/<int:draft_id>/reject")
@require_staff("staff", "supervisor")
def reject_triage_draft(draft_id):
    """Reject a draft without changing the confirmed request or bookings."""
    return _finalise_triage_draft(draft_id, "rejected")


@app.post("/api/triage-drafts/<int:draft_id>/abandon")
@require_staff("staff", "supervisor")
def abandon_triage_draft(draft_id):
    """Abandon a draft without changing the confirmed request or bookings."""
    return _finalise_triage_draft(draft_id, "abandoned")


def _finalise_triage_draft(draft_id, new_status):
    draft = db.session.get(TriageDraft, draft_id)
    if draft is None:
        return jsonify({"error": "Triage draft not found"}), 404

    record = db.session.get(SupportRequest, draft.request_id)
    if record is not None and record.merged_into_id is not None:
        return jsonify({"error": "Triage history for a merged original is read-only"}), 409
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
        if record is not None and record.merged_into_id is not None:
            return jsonify({"error": "Triage history for a merged original is read-only"}), 409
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


# US19 AC2/AC4: Supervisor-only endpoint for testing role-based access control.
@app.delete("/api/supervisor/purge")
@require_supervisor
def supervisor_purge():
    """Delete all support requests — supervisor only (US19 AC2/AC4)."""
    db.session.execute(update(DuplicateFlag).where(db.false()).values(decision=DuplicateFlag.decision))
    if db.session.scalar(db.select(DuplicateFlag.id).limit(1)) is not None:
        return _duplicate_error("Requests with duplicate review history are retained")
    db.session.query(SupportRequest).delete()
    db.session.commit()
    return "", 204


# US19 AC2: Global error handlers to prevent exposing system internals.
@app.errorhandler(400)
def bad_request(error):
    log_security_event("ERROR_400", str(error))
    return jsonify({"error": "Bad request"}), 400

@app.errorhandler(404)
def not_found(error):
    return jsonify({"error": "Resource not found"}), 404

@app.errorhandler(500)
def internal_error(error):
    log_security_event("ERROR_500", str(error))
    return jsonify({"error": "Internal server error"}), 500


def get_port():
    """Return the configured PORT, defaulting to 5000."""
    raw_port = os.getenv("PORT", "5000")
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise ValueError("PORT must be an integer") from exc

    if not 1 <= port <= 65535:
        raise ValueError("PORT must be between 1 and 65535")

    return port


def init_db():
    """Create missing tables and upgrade existing support requests in place."""
    with db.engine.begin() as connection:
        # Lock SQLite before checking the schema so concurrent upgrades serialize.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        db.metadata.create_all(connection)
        additions = {
            "support_request": {
                "first_started_at": "VARCHAR(32)",
                "requester_name": "TEXT",
                "merged_into_id": "INTEGER REFERENCES support_request (id)",
                "original_at_merge": "TEXT",
            },
            "booking": {"cancellation_reason": "TEXT"},
        }
        for table, fields in additions.items():
            columns = {column["name"] for column in inspect(connection).get_columns(table)}
            for name, definition in fields.items():
                if name not in columns:
                    connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_support_request_merged_into_id ON support_request (merged_into_id)"
        )


@app.cli.command("init-db")
def init_db_command():
    """Initialise or upgrade the Flask database before serving requests."""
    init_db()


if __name__ == "__main__":
    with app.app_context():
        init_db()

    # US19 AC2: Disable debug mode in production to prevent stack trace exposure.
    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    app.config["PROPAGATE_EXCEPTIONS"] = False  # Hide internal errors from clients.

    # Flask's debug server is only suitable for LOCAL development.
    app.run(debug=debug_mode, host="127.0.0.1", port=get_port())
