"""Supervisor-only endpoints (US19 AC2/AC4)."""

from flask import Blueprint, jsonify
from sqlalchemy import update

from app.controllers.duplicates_bp import _duplicate_error
from app.database import db
from app.models.duplicate_flag import DuplicateFlag
from app.models.support_request import SupportRequest
from app.utils.auth import require_supervisor

bp = Blueprint("supervisor", __name__, url_prefix="/api/supervisor")


# ---------------------------------------------------------------------------
# PURGE — delete all support requests (supervisor only).
# ---------------------------------------------------------------------------
@bp.route("/purge", methods=["DELETE"])
@require_supervisor
def supervisor_purge():
    """Delete all support requests — supervisor only (US19 AC2/AC4)."""
    # Acquire the writer before testing history so review cannot race the purge.
    db.session.execute(update(DuplicateFlag).where(db.false()).values(decision=DuplicateFlag.decision))
    if db.session.scalar(db.select(DuplicateFlag.id).limit(1)) is not None:
        return _duplicate_error("Requests with duplicate review history are retained")
    db.session.query(SupportRequest).delete()
    db.session.commit()
    return "", 204
