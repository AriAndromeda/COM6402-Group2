"""US08b – AI triage drafts stay isolated from confirmed records."""

from datetime import datetime, timezone

from app import Booking, CoolingCentre, SupportRequest, TriageDraft, db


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


class TestDraftIsolation:
    def test_triage_persists_isolated_draft(self, client, staff_headers):
        row = _create_request()
        before = {
            "category": row.category,
            "priority": row.priority,
            "status": row.status,
            "description": row.description,
        }

        resp = client.post(
            f"/api/requests/{row.id}/triage",
            headers=staff_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["draft"] is True
        assert body["applied"] is False
        assert body["request_unchanged"] is True
        assert body["bookings_unchanged"] is True
        assert body["draft_id"]

        draft = db.session.get(TriageDraft, body["draft_id"])
        assert draft is not None
        assert draft.request_id == row.id
        assert draft.status == "pending_review"
        assert draft.applied is False
        assert draft.summary
        assert draft.category

        db.session.refresh(row)
        assert row.category == before["category"]
        assert row.priority == before["priority"]
        assert row.status == before["status"]
        assert row.description == before["description"]

    def test_list_and_get_drafts(self, client, staff_headers):
        row = _create_request()
        first = client.post(
            f"/api/requests/{row.id}/triage",
            headers=staff_headers,
        ).get_json()
        second = client.post(
            f"/api/requests/{row.id}/triage",
            headers=staff_headers,
        ).get_json()

        listed = client.get(
            f"/api/requests/{row.id}/triage/drafts",
            headers=staff_headers,
        )
        assert listed.status_code == 200
        payload = listed.get_json()
        assert payload["count"] == 2
        ids = [d["id"] for d in payload["drafts"]]
        assert second["draft_id"] in ids
        assert first["draft_id"] in ids
        assert all(d["applied"] is False for d in payload["drafts"])
        assert all(d["draft"] is True for d in payload["drafts"])

        got = client.get(
            f"/api/triage-drafts/{second['draft_id']}",
            headers=staff_headers,
        )
        assert got.status_code == 200
        assert got.get_json()["id"] == second["draft_id"]
        assert got.get_json()["status"] == "pending_review"

    def test_reject_leaves_request_and_booking_unchanged(
        self, client, staff_headers
    ):
        row = _create_request(
            description="Urgent: vulnerable neighbour is unsafe in severe heat",
            category="welfare",
            priority="low",
        )
        centre, booking = _create_booking(row.id)
        triage = client.post(
            f"/api/requests/{row.id}/triage",
            headers=staff_headers,
        ).get_json()
        draft_id = triage["draft_id"]

        before = {
            "category": row.category,
            "priority": row.priority,
            "status": row.status,
            "booking_status": booking.status,
            "spaces": centre.spaces_available,
            "spaces_required": booking.spaces_required,
        }

        resp = client.post(
            f"/api/triage-drafts/{draft_id}/reject",
            headers=staff_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["status"] == "rejected"
        assert body["applied"] is False
        assert body["request_unchanged"] is True
        assert body["bookings_unchanged"] is True
        assert body["centres_unchanged"] is True
        assert body["draft"]["status"] == "rejected"
        assert body["draft"]["applied"] is False

        db.session.refresh(row)
        db.session.refresh(booking)
        db.session.refresh(centre)
        assert row.category == before["category"]
        assert row.priority == before["priority"]
        assert row.status == before["status"]
        assert booking.status == before["booking_status"]
        assert booking.spaces_required == before["spaces_required"]
        assert centre.spaces_available == before["spaces"]

    def test_abandon_leaves_records_unchanged(self, client, staff_headers):
        row = _create_request()
        centre, booking = _create_booking(row.id)
        triage = client.post(
            f"/api/requests/{row.id}/triage",
            headers=staff_headers,
        ).get_json()

        resp = client.post(
            f"/api/triage-drafts/{triage['draft_id']}/abandon",
            headers=staff_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["status"] == "abandoned"
        assert body["applied"] is False
        assert body["request_unchanged"] is True
        assert body["bookings_unchanged"] is True

        db.session.refresh(row)
        db.session.refresh(booking)
        db.session.refresh(centre)
        assert row.status == "new"
        assert booking.status == "confirmed"
        assert centre.spaces_available == 10

    def test_cannot_reject_abandoned_draft(self, client, staff_headers):
        row = _create_request()
        triage = client.post(
            f"/api/requests/{row.id}/triage",
            headers=staff_headers,
        ).get_json()
        client.post(
            f"/api/triage-drafts/{triage['draft_id']}/abandon",
            headers=staff_headers,
        )
        resp = client.post(
            f"/api/triage-drafts/{triage['draft_id']}/reject",
            headers=staff_headers,
        )
        assert resp.status_code == 409
        assert resp.get_json()["applied"] is False

        db.session.refresh(row)
        assert row.category == "cooling"
        assert row.priority == "medium"

    def test_draft_endpoints_require_staff_auth(self, client):
        row = _create_request()
        assert client.post(f"/api/requests/{row.id}/triage").status_code == 401
        assert client.get(
            f"/api/requests/{row.id}/triage/drafts"
        ).status_code == 401
        assert client.get("/api/triage-drafts/1").status_code == 401
        assert client.post("/api/triage-drafts/1/reject").status_code == 401
        assert client.post("/api/triage-drafts/1/abandon").status_code == 401

    def test_unknown_draft_returns_404(self, client, staff_headers):
        assert (
            client.get(
                "/api/triage-drafts/99999",
                headers=staff_headers,
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/triage-drafts/99999/reject",
                headers=staff_headers,
            ).status_code
            == 404
        )
