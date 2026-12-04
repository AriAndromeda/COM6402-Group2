"""Heat Shield – COM6402 Sprint 1 starter (MVC refactored).

Learning focus: Flask routes, JSON, SQLAlchemy and simple CRUD.
Support Requests, Cooling Centres and Bookings (US04c happy path).

This package replaces the original single-file app.py with a proper
Model-View-Controller architecture:

    models/      – SQLAlchemy ORM classes (data layer)
    controllers/ – Flask blueprints with route handlers (logic layer)
    utils/       – Security, encryption, auth, validation helpers
    __init__.py  – Application factory + re-exports for test compatibility
"""

import os
from datetime import datetime  # noqa: F401 – exposed as ``app.datetime`` for test clock patching

from flask import Flask, jsonify

from app.database import create_db, db


def create_app(config_overrides=None):
    """Application factory — creates and configures the Flask app.

    Parameters
    ----------
    config_overrides : dict, optional
        Extra configuration values to apply after defaults.

    Returns
    -------
    Flask
        Configured application instance with all blueprints registered.
    """
    # 1. Create Flask app and attach SQLAlchemy.
    app = Flask(__name__)
    create_db(app)

    if config_overrides:
        app.config.update(config_overrides)

    # US19 AC2: Disable debug mode in production to prevent stack trace exposure.
    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    # NOTE: PROPAGATE_EXCEPTIONS is left at its default (None) so Flask falls
    # back to ``self.testing or self.debug``:
    #   - tests (TESTING=True): unhandled exceptions propagate to the test
    #     client (e.g. test_us08d's rollback test expects the RuntimeError);
    #   - production (debug off): exceptions are swallowed and the generic
    #     500 handler below responds, keeping internals hidden (US19 AC2).

    # 2. Register blueprint controllers (routes layer).
    from app.controllers import (
        bookings_bp,
        captcha_bp,
        centres_bp,
        docs_bp,
        duplicates_bp,
        llm_bp,
        requests_bp,
        supervisor_bp,
        swagger_ui_bp,
    )

    app.register_blueprint(requests_bp)
    app.register_blueprint(centres_bp)
    app.register_blueprint(bookings_bp)
    app.register_blueprint(duplicates_bp)
    app.register_blueprint(captcha_bp)
    app.register_blueprint(docs_bp)
    app.register_blueprint(swagger_ui_bp)
    app.register_blueprint(supervisor_bp)
    app.register_blueprint(llm_bp)

    # 3. Health check endpoint (no blueprint needed for such a simple route).
    @app.get("/api/health")
    def health():
        return jsonify({"status": "ok"})

    # 4. Global error handlers (US19 AC2: prevent exposing system internals).
    from app.utils.security import log_security_event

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

    # 5. Database initialisation CLI (US12 first-start schema migration).
    from app.database import init_db

    @app.cli.command("init-db")
    def init_db_command():
        """Initialise or upgrade the Flask database before serving requests."""
        init_db()

    return app


# ---------------------------------------------------------------------------
# Re-export symbols that tests and the CLI expect at module level.
# The old monolithic app.py exposed these as module-level names, so the
# package root must keep exposing them: ``from app import generate_staff_token``
# and friends must continue to work unchanged.
# ---------------------------------------------------------------------------
from app.database import db, init_db  # noqa: E402 – must come after create_app()
from app.models import (             # noqa: E402
    SupportRequest,
    CoolingCentre,
    Booking,
    DuplicateFlag,
    StaffUser,
    AuditLog,
    SecurityAuditLog,
    TriageDraft,
    CaptchaNonce,
)
from app.utils import (              # noqa: E402
    ALLOWED_CATEGORIES,
    ALLOWED_PRIORITIES,
    ALLOWED_STATUSES,
    ENUM_FIELDS,
    MAX_AREA_LENGTH,
    MAX_DESCRIPTION_LENGTH,
    decrypt_field,
    encrypt_field,
    generate_staff_token,
    log_security_event,
    encode_for_output,
    provision_staff,
    require_staff,
    require_supervisor,
    sanitize_input,
    validate_enum,
)
# US08b/US08c helpers re-exported at package level (tests import from ``app``).
from app.controllers.llm_bp import (  # noqa: E402
    _close_triage_draft,
    ensure_triage_draft_us08c_columns,
)

# Build the default application so ``python app.py`` and tests work without
# explicitly calling create_app().
app = create_app()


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


if __name__ == "__main__":
    # Create missing tables and apply in-place SQLite upgrades (US12 / US08c).
    # Do not serve if the shared schema upgrade fails.
    try:
        with app.app_context():
            init_db()
    except Exception as exc:  # noqa: BLE001 — startup must not continue on schema failure
        raise SystemExit(f"Flask schema upgrade failed: {exc}") from exc

    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    app.run(debug=debug_mode, host="127.0.0.1", port=get_port())
