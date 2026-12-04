"""US08c – Staff review, edit, approve or reject of AI triage drafts."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import pytest
from sqlalchemy import event, text

from app import (
    AuditLog,
    Booking,
    CoolingCentre,
    StaffUser,
    SupportRequest,
    TriageDraft,
    app,
    db,
    ensure_triage_draft_us08c_columns,
    init_db,
)


def _create_request(
    *,
    description="Elderly resident in Bolton needs a cool space during the heatwave",
    category="cooling",
    area="Bolton",
    priority="medium",
    status="new",
):
    row = SupportRequest(
        description=description,
        category=category,
        area=area,
        priority=priority,
        status=status,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    db.session.add(row)
    db.session.commit()
    return row


def _create_booking(request_id):
    centre = CoolingCentre(
        name="Bolton Library Cooling Centre",
        area="Bolton",
        capacity=20,
        spaces_available=10,
        opening_hours="09:00-17:00",
        status="open",
    )
    db.session.add(centre)
    db.session.commit()
    booking = Booking(
        request_id=request_id,
        centre_id=centre.id,
        booking_date="2026-12-02",
        booking_time="14:00",
        spaces_required=2,
        status="confirmed",
    )
    db.session.add(booking)
    db.session.commit()
    return centre, booking


def _triage(client, staff_headers, request_id):
    resp = client.post(
        f"/api/requests/{request_id}/triage",
        headers=staff_headers,
    )
    assert resp.status_code == 200
    return resp.get_json()


class TestStaffReviewEdit:
    def test_staff_can_edit_pending_draft_without_applying(
        self, client, staff_headers
    ):
        row = _create_request(category="cooling", priority="low")
        triage = _triage(client, staff_headers, row.id)

        resp = client.patch(
            f"/api/triage-drafts/{triage['draft_id']}",
            headers=staff_headers,
            json={
                "revision": 0,
                "category": "welfare",
                "priority": "high",
                "summary": "Staff-edited summary for review",
                "rationale": "Adjusted after human review",
                "support_option": "Arrange a welfare check",
                "decision_note": "Raised priority after reading the case",
            },
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["applied"] is False
        assert body["request_unchanged"] is True
        assert body["draft"]["category"] == "welfare"
        assert body["draft"]["priority"] == "high"
        assert body["draft"]["summary"] == "Staff-edited summary for review"
        assert body["draft"]["last_edited_by_staff_id"] is not None
        assert body["draft"]["status"] == "pending_review"

        db.session.refresh(row)
        assert row.category == "cooling"
        assert row.priority == "low"

        audits = db.session.scalars(
            db.select(AuditLog).where(AuditLog.action == "triage_edit")
        ).all()
        assert len(audits) == 1
        assert audits[0].resource_type == "triage_draft"
        assert audits[0].resource_id == triage["draft_id"]

    def test_edit_rejects_invalid_payloads(self, client, staff_headers):
        row = _create_request()
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]

        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                data="not-json",
                content_type="text/plain",
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"revision": 0},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"revision": 0, "category": "not-a-real-category"},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"revision": 0, "priority": "not-a-priority"},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"revision": 0, "summary": "   "},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"revision": 0, "rationale": ""},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"revision": 0, "support_option": "  "},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"revision": 0, "incomplete": "yes"},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"revision": 0, "missing_fields": [1, 2]},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"revision": 0, "decision_note": 12},
            ).status_code
            == 400
        )
        # null missing_fields clears to an empty list
        cleared = client.patch(
            f"/api/triage-drafts/{draft_id}",
            headers=staff_headers,
            json={"revision": 0, "missing_fields": None},
        )
        assert cleared.status_code == 200
        assert cleared.get_json()["draft"]["missing_fields"] == []

    def test_cannot_edit_after_reject(self, client, staff_headers):
        row = _create_request()
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]
        client.post(
            f"/api/triage-drafts/{draft_id}/reject",
            headers=staff_headers,
            json={"revision": 0},
        )
        resp = client.patch(
            f"/api/triage-drafts/{draft_id}",
            headers=staff_headers,
            json={"revision": 1, "priority": "high"},
        )
        assert resp.status_code == 409


class TestApproveAndReject:
    def test_approve_saves_request_and_records_staff(
        self, client, staff_headers
    ):
        row = _create_request(category="cooling", priority="low")
        centre, booking = _create_booking(row.id)
        triage = _triage(client, staff_headers, row.id)
        draft_id = triage["draft_id"]

        client.patch(
            f"/api/triage-drafts/{draft_id}",
            headers=staff_headers,
            json={
                "revision": 0,
                "category": "welfare",
                "priority": "critical",
                "incomplete": False,
                "missing_fields": [],
            },
        )

        resp = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
            json={"revision": 1, "decision_note": "Approved after welfare review"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["applied"] is True
        assert body["status"] == "approved"
        assert body["bookings_unchanged"] is True
        assert body["request"]["category"] == "welfare"
        assert body["request"]["priority"] == "critical"
        assert body["draft"]["applied"] is True
        assert body["draft"]["draft"] is False
        assert body["draft"]["decided_by_staff_id"] is not None
        assert body["draft"]["decision_note"] == "Approved after welfare review"
        assert body["audit"]["action"] == "triage_approve"
        assert body["audit"]["staff_user_id"] == body["draft"]["decided_by_staff_id"]

        db.session.refresh(row)
        db.session.refresh(booking)
        db.session.refresh(centre)
        assert row.category == "welfare"
        assert row.priority == "critical"
        assert booking.status == "confirmed"
        assert centre.spaces_available == 10

    def test_reject_leaves_records_unchanged_and_audits(
        self, client, staff_headers
    ):
        row = _create_request(category="cooling", priority="medium")
        centre, booking = _create_booking(row.id)
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]

        resp = client.post(
            f"/api/triage-drafts/{draft_id}/reject",
            headers=staff_headers,
            json={"revision": 0, "decision_note": "Not enough evidence"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["applied"] is False
        assert body["request_unchanged"] is True
        assert body["bookings_unchanged"] is True
        assert body["draft"]["status"] == "rejected"
        assert body["draft"]["decided_by_staff_id"] is not None
        assert body["audit"]["action"] == "triage_rejected"

        db.session.refresh(row)
        db.session.refresh(booking)
        db.session.refresh(centre)
        assert row.category == "cooling"
        assert row.priority == "medium"
        assert booking.status == "confirmed"
        assert centre.spaces_available == 10

    def test_cannot_approve_incomplete_draft(self, client, staff_headers):
        row = _create_request(description="?")
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]
        draft = db.session.get(TriageDraft, draft_id)
        assert draft.incomplete is True

        resp = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
            json={"revision": 0},
        )
        assert resp.status_code == 400
        assert resp.get_json()["applied"] is False
        db.session.refresh(row)
        assert row.priority == "medium"

    def test_approve_and_reject_reject_bad_decision_note(
        self, client, staff_headers
    ):
        row = _create_request()
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]
        assert (
            client.post(
                f"/api/triage-drafts/{draft_id}/approve",
                headers=staff_headers,
                json={"revision": 0, "decision_note": 99},
            ).status_code
            == 400
        )
        assert (
            client.post(
                f"/api/triage-drafts/{draft_id}/reject",
                headers=staff_headers,
                json={"revision": 0, "decision_note": ["nope"]},
            ).status_code
            == 400
        )

    def test_cannot_approve_twice(self, client, staff_headers):
        row = _create_request()
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]
        assert (
            client.post(
                f"/api/triage-drafts/{draft_id}/approve",
                headers=staff_headers,
                json={"revision": 0},
            ).status_code
            == 200
        )
        resp = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
            json={"revision": 1},
        )
        assert resp.status_code == 409

    def test_approve_unknown_draft_and_missing_request(
        self, client, staff_headers
    ):
        assert (
            client.post(
                "/api/triage-drafts/99999/approve",
                headers=staff_headers,
            ).status_code
            == 404
        )

        row = _create_request()
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]
        draft = db.session.get(TriageDraft, draft_id)
        # Simulate orphan draft (request removed) for the guard path.
        draft.request_id = 99999
        db.session.commit()
        resp = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
            json={"revision": 0},
        )
        assert resp.status_code == 404

    def test_edit_and_approve_require_auth(self, client):
        assert client.patch("/api/triage-drafts/1", json={}).status_code == 401
        assert client.post("/api/triage-drafts/1/approve").status_code == 401

    def test_edit_unknown_draft_404(self, client, staff_headers):
        assert (
            client.patch(
                "/api/triage-drafts/99999",
                headers=staff_headers,
                json={"priority": "high"},
            ).status_code
            == 404
        )

    def test_edit_clears_incomplete_then_approve(self, client, staff_headers):
        row = _create_request(description="?")
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]
        edited = client.patch(
            f"/api/triage-drafts/{draft_id}",
            headers=staff_headers,
            json={
                "revision": 0,
                "summary": "Enough detail after staff clarification",
                "category": "cooling",
                "priority": "high",
                "rationale": "Staff completed the missing context",
                "support_option": "Offer booking at a nearby cooling centre",
                "incomplete": False,
                "missing_fields": [],
            },
        )
        assert edited.status_code == 200
        body = edited.get_json()["draft"]
        assert body["incomplete"] is False
        assert body["staff_assessment_edited"] is True

        approved = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
            json={"revision": 1},
        )
        assert approved.status_code == 200
        db.session.refresh(row)
        assert row.category == "cooling"
        assert row.priority == "high"

    def test_cannot_approve_help_draft_by_clearing_incomplete_only(
        self, client, staff_headers
    ):
        """Flag-only edit on an incomplete-guard draft is not a staff assessment."""
        row = _create_request(description="Help")
        triage = _triage(client, staff_headers, row.id)
        draft_id = triage["draft_id"]
        assert triage["suggestion"]["incomplete"] is True
        assert triage["generation_path"] == "incomplete_guard"

        edited = client.patch(
            f"/api/triage-drafts/{draft_id}",
            headers=staff_headers,
            json={
                "revision": 0,
                "incomplete": False,
                "missing_fields": [],
            },
        )
        assert edited.status_code == 200
        draft_body = edited.get_json()["draft"]
        assert draft_body["incomplete"] is False
        assert draft_body["missing_fields"] == []
        assert draft_body["staff_assessment_edited"] is False

        resp = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
            json={"revision": 1},
        )
        assert resp.status_code == 400
        body = resp.get_json()
        assert body["applied"] is False
        assert "staff assessment" in body["error"].lower()
        db.session.refresh(row)
        assert row.priority == "medium"

    def test_cannot_approve_by_resubmitting_unchanged_ai_assessment(
        self, client, staff_headers
    ):
        """Echoing the AI assessment text must not unlock incomplete-guard approve."""
        row = _create_request(description="Help")
        triage = _triage(client, staff_headers, row.id)
        draft_id = triage["draft_id"]
        suggestion = triage["suggestion"]
        assert suggestion["incomplete"] is True
        assert triage["generation_path"] == "incomplete_guard"

        echoed = client.patch(
            f"/api/triage-drafts/{draft_id}",
            headers=staff_headers,
            json={
                "revision": 0,
                "summary": suggestion["summary"],
                "category": suggestion["category"],
                "priority": suggestion["priority"],
                "rationale": suggestion["rationale"],
                "support_option": suggestion["support_option"],
                "incomplete": False,
                "missing_fields": [],
            },
        )
        assert echoed.status_code == 200
        draft_body = echoed.get_json()["draft"]
        assert draft_body["incomplete"] is False
        assert draft_body["missing_fields"] == []
        assert draft_body["staff_assessment_edited"] is False

        resp = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
            json={"revision": 1},
        )
        assert resp.status_code == 400
        body = resp.get_json()
        assert body["applied"] is False
        assert "staff assessment" in body["error"].lower()
        db.session.refresh(row)
        assert row.priority == "medium"

    def test_triage_passes_plaintext_area_when_encryption_enabled(
        self, client, staff_headers, monkeypatch
    ):
        """Area is stored plaintext; triage must not feed decrypt's failure sentinel."""
        import importlib

        from cryptography.fernet import Fernet

        import app as app_module
        from triage import generate_triage_draft as real_generate

        llm_module = importlib.import_module("app.controllers.llm_bp")
        key = Fernet.generate_key()
        fernet = Fernet(key)

        def patched_encrypt(plaintext):
            if plaintext is None:
                return None
            return fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

        def patched_decrypt(ciphertext):
            if ciphertext is None:
                return None
            try:
                return fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
            except Exception:
                return "[encrypted]"

        monkeypatch.setattr(app_module, "encrypt_field", patched_encrypt)
        monkeypatch.setattr(app_module, "decrypt_field", patched_decrypt)

        captured = {}

        def capture_generate(request_data):
            captured["area"] = request_data.get("area")
            captured["description"] = request_data.get("description")
            return real_generate(request_data)

        monkeypatch.setattr(llm_module, "generate_triage_draft", capture_generate)

        created = client.post(
            "/api/requests",
            json={
                "description": (
                    "Elderly resident in Bolton needs a cool space during "
                    "the heatwave"
                ),
                "category": "cooling",
                "area": "Bolton",
                "priority": "medium",
            },
        )
        assert created.status_code == 201
        request_id = created.get_json()["id"]

        # Confirm description is ciphertext in the DB while area stays plain.
        row = db.session.get(SupportRequest, request_id)
        assert row.area == "Bolton"
        assert row.description != (
            "Elderly resident in Bolton needs a cool space during the heatwave"
        )

        _triage(client, staff_headers, request_id)
        assert captured["area"] == "Bolton"
        assert captured["area"] != "[encrypted]"
        assert "Elderly resident" in captured["description"]

    def test_cannot_approve_when_missing_fields_remain(
        self, client, staff_headers
    ):
        """Clearing incomplete alone must not bypass missing-field checks."""
        row = _create_request()
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]
        edited = client.patch(
            f"/api/triage-drafts/{draft_id}",
            headers=staff_headers,
            json={
                "revision": 0,
                "incomplete": False,
                "missing_fields": ["area"],
            },
        )
        assert edited.status_code == 200
        assert edited.get_json()["draft"]["incomplete"] is False
        assert edited.get_json()["draft"]["missing_fields"] == ["area"]

        resp = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
            json={"revision": 1},
        )
        assert resp.status_code == 400
        assert resp.get_json()["applied"] is False
        draft = db.session.get(TriageDraft, draft_id)
        assert draft.status == "pending_review"
        assert draft.applied is False
        db.session.refresh(row)
        assert row.priority == "medium"

    def test_malformed_json_rejected_without_changing_draft(
        self, client, staff_headers
    ):
        row = _create_request()
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]
        headers = {
            **staff_headers,
            "Content-Type": "application/json",
        }
        for method, path in (
            ("post", f"/api/triage-drafts/{draft_id}/approve"),
            ("post", f"/api/triage-drafts/{draft_id}/reject"),
            ("post", f"/api/triage-drafts/{draft_id}/abandon"),
        ):
            resp = getattr(client, method)(
                path,
                headers=headers,
                data="{not-json",
            )
            assert resp.status_code == 400, path
            assert "JSON object" in resp.get_json()["error"]

        draft = db.session.get(TriageDraft, draft_id)
        assert draft.status == "pending_review"
        assert draft.applied is False
        assert draft.decided_by_staff_id is None

        # A decision with the current revision is still available after malformed input.
        assert (
            client.post(
                f"/api/triage-drafts/{draft_id}/reject",
                headers=staff_headers,
                json={"revision": 0},
            ).status_code
            == 200
        )

    def test_decision_paths_roll_back_when_audit_fails(
        self, client, staff_headers, monkeypatch
    ):
        """Draft mutations must not stick if audit recording raises."""
        import importlib

        def boom(*_args, **_kwargs):
            raise RuntimeError("audit write failed")

        # ``app.controllers.llm_bp`` is the Blueprint re-export; patch the module.
        llm_module = importlib.import_module("app.controllers.llm_bp")
        monkeypatch.setattr(llm_module, "_record_triage_decision", boom)

        row = _create_request()
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]

        with pytest.raises(RuntimeError, match="audit write failed"):
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"revision": 0, "priority": "high", "decision_note": "edit attempt"},
            )
        draft = db.session.get(TriageDraft, draft_id)
        db.session.refresh(draft)
        assert draft.status == "pending_review"
        assert draft.priority == "medium"
        assert draft.last_edited_by_staff_id is None

        with pytest.raises(RuntimeError, match="audit write failed"):
            client.post(
                f"/api/triage-drafts/{draft_id}/approve",
                headers=staff_headers,
                json={"revision": 0},
            )
        db.session.refresh(draft)
        db.session.refresh(row)
        assert draft.status == "pending_review"
        assert draft.applied is False
        assert row.priority == "medium"

        with pytest.raises(RuntimeError, match="audit write failed"):
            client.post(
                f"/api/triage-drafts/{draft_id}/reject",
                headers=staff_headers,
                json={"revision": 0},
            )
        db.session.refresh(draft)
        assert draft.status == "pending_review"
        assert draft.decided_by_staff_id is None

    def test_cannot_approve_when_required_text_fields_blank(
        self, client, staff_headers
    ):
        """Empty summary/rationale/etc. blocks approve even if incomplete=false."""
        row = _create_request()
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]
        draft = db.session.get(TriageDraft, draft_id)
        draft.incomplete = False
        draft.missing_fields_json = "[]"
        draft.summary = "   "
        db.session.commit()

        resp = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
            json={"revision": 0},
        )
        assert resp.status_code == 400
        assert resp.get_json()["applied"] is False
        db.session.refresh(draft)
        assert draft.status == "pending_review"
        assert draft.applied is False

    def test_approve_reports_incomplete_when_claim_loses_to_flag(
        self, client, staff_headers, monkeypatch
    ):
        """If the atomic claim fails and the draft is still pending but incomplete."""
        import importlib
        from types import SimpleNamespace

        llm_module = importlib.import_module("app.controllers.llm_bp")
        real_block = llm_module._draft_approval_block_reason
        calls = {"n": 0}

        def skip_precheck_then_real(draft):
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            return real_block(draft)

        monkeypatch.setattr(
            llm_module, "_draft_approval_block_reason", skip_precheck_then_real
        )

        row = _create_request()
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]
        draft = db.session.get(TriageDraft, draft_id)
        draft.incomplete = True
        db.session.commit()

        monkeypatch.setattr(
            llm_module.db.session,
            "execute",
            lambda *_args, **_kwargs: SimpleNamespace(rowcount=0),
        )

        resp = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
            json={"revision": 0},
        )
        assert resp.status_code == 400
        body = resp.get_json()
        assert body["applied"] is False
        assert "Incomplete" in body["error"]
        db.session.refresh(draft)
        assert draft.status == "pending_review"
        assert draft.applied is False

    def test_approve_rolls_back_claim_if_post_check_finds_incomplete(
        self, client, staff_headers, monkeypatch
    ):
        """Successful claim must still roll back if post-claim completeness fails."""
        import importlib

        llm_module = importlib.import_module("app.controllers.llm_bp")
        calls = {"n": 0}

        def flaky_block_reason(draft):
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            return "Incomplete drafts cannot be approved; edit or reject them"

        monkeypatch.setattr(
            llm_module, "_draft_approval_block_reason", flaky_block_reason
        )

        row = _create_request()
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]

        resp = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
            json={"revision": 0},
        )
        assert resp.status_code == 400
        assert resp.get_json()["applied"] is False
        draft = db.session.get(TriageDraft, draft_id)
        db.session.refresh(draft)
        assert draft.status == "pending_review"
        assert draft.applied is False
        db.session.refresh(row)
        assert row.priority == "medium"


@pytest.fixture
def us08c_file_db(tmp_path):
    """File SQLite DB so concurrent approve/reject tests share one database."""
    database_path = tmp_path / "us08c_test.db"
    app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{database_path.as_posix()}",
    )
    engines = db._app_engines.setdefault(app, {})
    for engine in list(engines.values()):
        engine.dispose()
    engines.clear()
    engines[None] = db._make_engine(
        None,
        {
            "url": app.config["SQLALCHEMY_DATABASE_URI"],
            "connect_args": {"timeout": 10},
        },
        app,
    )
    token = "us08c-concurrency-test-token"
    with app.app_context():
        db.create_all()
        db.session.add(
            StaffUser(
                username="us08c_concurrency_staff",
                role="staff",
                token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
                is_active=True,
            )
        )
        db.session.commit()
        yield app.test_client(), token
        db.session.remove()
        db.drop_all()


def test_concurrent_approve_and_reject_only_one_wins(us08c_file_db):
    """Competing approve/reject must not both succeed (atomic decision)."""
    client, token = us08c_file_db
    headers = {"Authorization": f"Bearer {token}"}

    request_resp = client.post(
        "/api/requests",
        json={
            "description": "Concurrent draft decision case",
            "category": "cooling",
            "area": "Bolton",
        },
    )
    assert request_resp.status_code == 201
    request_id = request_resp.get_json()["id"]

    triage = client.post(
        f"/api/requests/{request_id}/triage",
        headers=headers,
    )
    assert triage.status_code == 200
    draft_id = triage.get_json()["draft_id"]

    barrier = Barrier(2, timeout=10)

    def synchronise_draft_load(target, context):
        if target.id == draft_id:
            barrier.wait()

    event.listen(TriageDraft, "load", synchronise_draft_load)

    def decide(path):
        with app.test_client() as thread_client:
            return thread_client.post(
                f"/api/triage-drafts/{draft_id}/{path}",
                headers=headers,
                json={"revision": 0},
            ).status_code

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(decide, ["approve", "reject"]))
    finally:
        event.remove(TriageDraft, "load", synchronise_draft_load)

    assert sorted(results) == [200, 409]

    with app.app_context():
        draft = db.session.get(TriageDraft, draft_id)
        assert draft is not None
        assert draft.status in ("approved", "rejected")
        assert draft.status != "pending_review"
        audits = db.session.scalars(
            db.select(AuditLog).where(
                AuditLog.resource_type == "triage_draft",
                AuditLog.resource_id == draft_id,
                AuditLog.action.in_(("triage_approve", "triage_rejected")),
            )
        ).all()
        assert len(audits) == 1
        expected_action = (
            "triage_approve"
            if draft.status == "approved"
            else "triage_rejected"
        )
        assert draft.applied is (draft.status == "approved")
        assert audits[0].action == expected_action


def test_approve_persists_draft_and_audit_together(client, staff_headers):
    """Approve must leave draft + audit durable after one successful response."""
    row = _create_request(category="cooling", priority="low")
    draft_id = _triage(client, staff_headers, row.id)["draft_id"]

    resp = client.post(
        f"/api/triage-drafts/{draft_id}/approve",
        headers=staff_headers,
        json={"revision": 0, "decision_note": "Single transaction check"},
    )
    assert resp.status_code == 200

    draft = db.session.get(TriageDraft, draft_id)
    audits = db.session.scalars(
        db.select(AuditLog).where(
            AuditLog.resource_type == "triage_draft",
            AuditLog.resource_id == draft_id,
            AuditLog.action == "triage_approve",
        )
    ).all()
    assert draft.status == "approved"
    assert draft.applied is True
    assert draft.decision_note == "Single transaction check"
    assert len(audits) == 1


def test_edit_persists_draft_and_audit_together(client, staff_headers):
    """Edit must leave draft + audit durable after one successful response."""
    row = _create_request(category="cooling", priority="low")
    draft_id = _triage(client, staff_headers, row.id)["draft_id"]

    resp = client.patch(
        f"/api/triage-drafts/{draft_id}",
        headers=staff_headers,
        json={
            "revision": 0,
            "priority": "high",
            "decision_note": "Edit transaction check",
        },
    )
    assert resp.status_code == 200

    draft = db.session.get(TriageDraft, draft_id)
    audits = db.session.scalars(
        db.select(AuditLog).where(
            AuditLog.resource_type == "triage_draft",
            AuditLog.resource_id == draft_id,
            AuditLog.action == "triage_edit",
        )
    ).all()
    assert draft.status == "pending_review"
    assert draft.priority == "high"
    assert draft.decision_note == "Edit transaction check"
    assert draft.last_edited_by_staff_id is not None
    assert len(audits) == 1


def test_concurrent_edit_and_approve_keeps_pending_claim(us08c_file_db):
    """Edit cannot overwrite a draft once approve has claimed it.

    Both actors submit the same revision. A winning edit requires staff
    to review the new revision before approval.
    """
    client, token = us08c_file_db
    headers = {"Authorization": f"Bearer {token}"}

    request_resp = client.post(
        "/api/requests",
        json={
            "description": "Concurrent draft edit vs approve case",
            "category": "cooling",
            "area": "Bolton",
        },
    )
    assert request_resp.status_code == 201
    request_id = request_resp.get_json()["id"]

    triage = client.post(
        f"/api/requests/{request_id}/triage",
        headers=headers,
    )
    assert triage.status_code == 200
    draft_id = triage.get_json()["draft_id"]

    barrier = Barrier(2, timeout=10)

    def synchronise_draft_load(target, context):
        if target.id == draft_id:
            barrier.wait()

    event.listen(TriageDraft, "load", synchronise_draft_load)

    def edit_draft():
        with app.test_client() as thread_client:
            return thread_client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=headers,
                json={"revision": 0, "priority": "critical", "decision_note": "edit race"},
            ).status_code

    def approve_draft():
        with app.test_client() as thread_client:
            return thread_client.post(
                f"/api/triage-drafts/{draft_id}/approve",
                headers=headers,
                json={"revision": 0, "decision_note": "approve race"},
            ).status_code

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            edit_future = executor.submit(edit_draft)
            approve_future = executor.submit(approve_draft)
            edit_status = edit_future.result()
            approve_status = approve_future.result()
    finally:
        event.remove(TriageDraft, "load", synchronise_draft_load)

    assert sorted([edit_status, approve_status]) == [200, 409]
    if edit_status == 200:
        refreshed = client.get(f"/api/triage-drafts/{draft_id}", headers=headers).get_json()
        assert refreshed["status"] == "pending_review"
        assert refreshed["priority"] == "critical"
        assert client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=headers,
            json={"revision": refreshed["revision"]},
        ).status_code == 200

    with app.app_context():
        draft = db.session.get(TriageDraft, draft_id)
        assert draft is not None
        assert draft.status == "approved"
        assert draft.applied is True
        approve_audits = db.session.scalars(
            db.select(AuditLog).where(
                AuditLog.resource_type == "triage_draft",
                AuditLog.resource_id == draft_id,
                AuditLog.action == "triage_approve",
            )
        ).all()
        assert len(approve_audits) == 1
        edit_audits = db.session.scalars(
            db.select(AuditLog).where(
                AuditLog.resource_type == "triage_draft",
                AuditLog.resource_id == draft_id,
                AuditLog.action == "triage_edit",
            )
        ).all()
        assert len(edit_audits) == (1 if edit_status == 200 else 0)

    # Approved drafts stay locked against further edits.
    follow_up = client.patch(
        f"/api/triage-drafts/{draft_id}",
        headers=headers,
        json={"revision": 2 if edit_status == 200 else 1, "priority": "low"},
    )
    assert follow_up.status_code == 409


def test_ensure_triage_draft_us08c_columns_upgrades_legacy_table(tmp_path):
    """Existing US08b triage_draft tables gain US08c columns without recreate."""
    database_path = tmp_path / "legacy_us08b.db"
    app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{database_path.as_posix()}",
    )
    engines = db._app_engines.setdefault(app, {})
    for engine in list(engines.values()):
        engine.dispose()
    engines.clear()
    engines[None] = db._make_engine(
        None,
        {
            "url": app.config["SQLALCHEMY_DATABASE_URI"],
            "connect_args": {"timeout": 10},
        },
        app,
    )

    with app.app_context():
        db.session.execute(text(
            """
            CREATE TABLE triage_draft (
                id INTEGER PRIMARY KEY,
                request_id INTEGER NOT NULL,
                summary TEXT NOT NULL,
                category VARCHAR(50) NOT NULL,
                priority VARCHAR(20) NOT NULL,
                rationale TEXT NOT NULL,
                support_option TEXT NOT NULL,
                incomplete BOOLEAN NOT NULL DEFAULT 0,
                missing_fields_json TEXT NOT NULL DEFAULT '[]',
                status VARCHAR(20) NOT NULL DEFAULT 'pending_review',
                applied BOOLEAN NOT NULL DEFAULT 0,
                provider VARCHAR(40),
                mode VARCHAR(20),
                model VARCHAR(80),
                simulated BOOLEAN NOT NULL DEFAULT 1,
                is_live BOOLEAN NOT NULL DEFAULT 0,
                generation_path VARCHAR(60),
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
            """
        ))
        db.session.commit()

        before = {
            row[1]
            for row in db.session.execute(text("PRAGMA table_info(triage_draft)")).all()
        }
        assert "decided_by_staff_id" not in before
        assert "decision_note" not in before

        ensure_triage_draft_us08c_columns()
        ensure_triage_draft_us08c_columns()  # idempotent

        after = {
            row[1]
            for row in db.session.execute(text("PRAGMA table_info(triage_draft)")).all()
        }
        assert {
            "last_edited_by_staff_id",
            "staff_assessment_edited",
            "decided_by_staff_id",
            "decided_at",
            "decision_note",
        }.issubset(after)

        db.session.remove()
        db.drop_all()


def test_init_db_upgrades_legacy_triage_draft_columns(tmp_path):
    """init_db() must ALTER existing US08b triage_draft tables in place."""
    database_path = tmp_path / "legacy_us08b_init_db.db"
    app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{database_path.as_posix()}",
    )
    engines = db._app_engines.setdefault(app, {})
    for engine in list(engines.values()):
        engine.dispose()
    engines.clear()
    engines[None] = db._make_engine(
        None,
        {
            "url": app.config["SQLALCHEMY_DATABASE_URI"],
            "connect_args": {"timeout": 10},
        },
        app,
    )

    with app.app_context():
        db.session.execute(text(
            """
            CREATE TABLE triage_draft (
                id INTEGER PRIMARY KEY,
                request_id INTEGER NOT NULL,
                summary TEXT NOT NULL,
                category VARCHAR(50) NOT NULL,
                priority VARCHAR(20) NOT NULL,
                rationale TEXT NOT NULL,
                support_option TEXT NOT NULL,
                incomplete BOOLEAN NOT NULL DEFAULT 0,
                missing_fields_json TEXT NOT NULL DEFAULT '[]',
                status VARCHAR(20) NOT NULL DEFAULT 'pending_review',
                applied BOOLEAN NOT NULL DEFAULT 0,
                provider VARCHAR(40),
                mode VARCHAR(20),
                model VARCHAR(80),
                simulated BOOLEAN NOT NULL DEFAULT 1,
                is_live BOOLEAN NOT NULL DEFAULT 0,
                generation_path VARCHAR(60),
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
            """
        ))
        db.session.commit()

        before = {
            row[1]
            for row in db.session.execute(text("PRAGMA table_info(triage_draft)")).all()
        }
        assert "decided_by_staff_id" not in before

        init_db()
        init_db()  # repeatable

        after = {
            row[1]
            for row in db.session.execute(text("PRAGMA table_info(triage_draft)")).all()
        }
        assert {
            "last_edited_by_staff_id",
            "staff_assessment_edited",
            "decided_by_staff_id",
            "decided_at",
            "decision_note",
        }.issubset(after)

        db.session.remove()
        db.drop_all()
