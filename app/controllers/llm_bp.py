"""LLM adapter and AI triage controller (US13 / US08a).

US13 – configurable LLM integration (Sprint 1 attempt): mock provider by
default; live OpenAI-compatible calls are opt-in via HEATSHIELD_LLM_* env
vars (see the ``llm_adapter`` module). Credentials never leave the process.

US08a – AI triage drafts: staff review only, never auto-applied to the
stored support request.
"""

from flask import Blueprint, jsonify, request

# Resolve decrypt_field through the ``app`` package at call time so tests can
# monkey-patch ``app.decrypt_field`` exactly as they did against the old
# monolithic app.py (see test_us19's ``encryption_key`` fixture).
import app

from app.database import db
from app.models.support_request import SupportRequest
from app.utils.auth import require_staff

from llm_adapter import MAX_PROMPT_LENGTH, get_adapter
from triage import generate_triage_draft

bp = Blueprint("llm", __name__)


# US13 – LLM adapter status and generate (Sprint 1 attempt).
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


# US08a – AI triage draft (staff review only; never auto-applies).
@bp.post("/api/requests/<int:request_id>/triage")
@require_staff("staff", "supervisor")
def triage_support_request(request_id):
    """Generate an AI triage *draft* for a support request.

    Returns summary, category, priority, rationale and support option for
    staff review. Does not modify the stored support request.
    """
    record = db.session.get(SupportRequest, request_id)
    if record is None:
        return jsonify({"error": "Support request not found"}), 404

    # Snapshot fields before triage so tests can prove nothing was applied.
    before = {
        "description": record.description,
        "category": record.category,
        "area": record.area,
        "priority": record.priority,
        "status": record.status,
        "updated_at": str(record.updated_at),
    }

    draft_input = {
        "description": app.decrypt_field(record.description),
        "category": record.category,
        "area": app.decrypt_field(record.area),
        "priority": record.priority,
        "status": record.status,
    }
    suggestion = generate_triage_draft(draft_input)

    # Re-load and confirm the persisted row is unchanged.
    db.session.refresh(record)
    after = {
        "description": record.description,
        "category": record.category,
        "area": record.area,
        "priority": record.priority,
        "status": record.status,
        "updated_at": str(record.updated_at),
    }
    unchanged = before == after

    # Provider/mode/simulated come from the adapter call inside triage — not
    # from a separate status lookup that could disagree with how the draft
    # was actually produced.
    return jsonify({
        "request_id": record.id,
        "draft": True,
        "status": "pending_review",
        "applied": False,
        "request_unchanged": unchanged,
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
            "or support action is confirmed."
        ),
    })
