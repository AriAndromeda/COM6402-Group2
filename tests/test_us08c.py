"""US08c – Staff review, edit, approve or reject of AI triage drafts."""

from datetime import datetime, timezone

from app import AuditLog, Booking, CoolingCentre, SupportRequest, TriageDraft, db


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
                json={},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"category": "not-a-real-category"},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"priority": "not-a-priority"},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"summary": "   "},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"rationale": ""},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"support_option": "  "},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"incomplete": "yes"},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"missing_fields": [1, 2]},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/triage-drafts/{draft_id}",
                headers=staff_headers,
                json={"decision_note": 12},
            ).status_code
            == 400
        )
        # null missing_fields clears to an empty list
        cleared = client.patch(
            f"/api/triage-drafts/{draft_id}",
            headers=staff_headers,
            json={"missing_fields": None},
        )
        assert cleared.status_code == 200
        assert cleared.get_json()["draft"]["missing_fields"] == []

    def test_cannot_edit_after_reject(self, client, staff_headers):
        row = _create_request()
        draft_id = _triage(client, staff_headers, row.id)["draft_id"]
        client.post(
            f"/api/triage-drafts/{draft_id}/reject",
            headers=staff_headers,
        )
        resp = client.patch(
            f"/api/triage-drafts/{draft_id}",
            headers=staff_headers,
            json={"priority": "high"},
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
                "category": "welfare",
                "priority": "critical",
                "incomplete": False,
                "missing_fields": [],
            },
        )

        resp = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
            json={"decision_note": "Approved after welfare review"},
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
            json={"decision_note": "Not enough evidence"},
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
                json={"decision_note": 99},
            ).status_code
            == 400
        )
        assert (
            client.post(
                f"/api/triage-drafts/{draft_id}/reject",
                headers=staff_headers,
                json={"decision_note": ["nope"]},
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
            ).status_code
            == 200
        )
        resp = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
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
        assert edited.get_json()["draft"]["incomplete"] is False

        approved = client.post(
            f"/api/triage-drafts/{draft_id}/approve",
            headers=staff_headers,
        )
        assert approved.status_code == 200
        db.session.refresh(row)
        assert row.category == "cooling"
        assert row.priority == "high"
