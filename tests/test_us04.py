"""Tests for US04a (Create requests) and US04b (Update requests).

Covers all acceptance criteria checklists:
  - Required field validation
  - Enumerated value validation (priority, status, category)
  - Unique ID returned on create
  - Default values when optional fields omitted
  - Welfare / practical-assistance records with minimal fields
  - PATCH update persistence and retrieval round-trip
  - Unknown field rejection
  - Edge cases: empty strings, whitespace-only, non-string types
"""

from typing import Literal

from flask.testing import FlaskClient
import pytest
from app import app, db


@pytest.fixture
def client():
    """Provide a test client with an in-memory SQLite database.

    Saves and restores the original config so tests don't mutate globals
    (Issue #3).  Each test gets a fresh empty database.
    """
    _original_uri = app.config["SQLALCHEMY_DATABASE_URI"]
    _original_testing = app.config.get("TESTING")
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite://"
    app.config["TESTING"] = True

    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.create_all()
        try:
            yield app.test_client()
        finally:
            db.session.remove()
            db.drop_all()

    # Restore original config values.
    app.config["SQLALCHEMY_DATABASE_URI"] = _original_uri
    if _original_testing is not None:
        app.config["TESTING"] = _original_testing

# ======================================================================
# US04a — Create requests (Acceptance Criteria 1–5)
# ======================================================================

class TestUS04aCreateRequests:
    """US04a: Implement create endpoint that validates required fields."""

    # --- AC item 1: Define the required fields for creating a support request

    def test_create_missing_description_returns_400(self, client: FlaskClient):
        resp = client.post(
            "/api/requests", json={"category": "welfare", "area": "Bolton"}
        )
        assert resp.status_code == 400
        assert "description" in resp.json["error"].lower()

    def test_create_missing_category_returns_400(self, client: FlaskClient):
        resp = client.post(
            "/api/requests", json={"description": "Help needed", "area": "Bolton"}
        )
        assert resp.status_code == 400
        assert "category" in resp.json["error"].lower()

    def test_create_missing_area_returns_400(self, client: FlaskClient):
        resp = client.post(
            "/api/requests", json={"description": "Help needed", "category": "welfare"}
        )
        assert resp.status_code == 400
        assert "area" in resp.json["error"].lower()

    def test_create_empty_string_description_returns_400(self, client: FlaskClient):
        resp = client.post(
            "/api/requests",
            json={"description": "", "category": "welfare", "area": "Bolton"},
        )
        assert resp.status_code == 400

    def test_create_whitespace_only_description_returns_400(self, client: FlaskClient):
        resp = client.post(
            "/api/requests",
            json={"description": "   ", "category": "welfare", "area": "Bolton"},
        )
        assert resp.status_code == 400

    # --- Non-string types for required fields (Issue #5)

    def test_create_int_description_returns_400(self, client: FlaskClient):
        """Non-string type for a required field must be rejected."""
        resp = client.post(
            "/api/requests",
            json={"description": 123, "category": "welfare", "area": "Bolton"},
        )
        assert resp.status_code == 400
        assert "description" in resp.json["error"].lower()

    def test_create_none_category_returns_400(self, client: FlaskClient):
        resp = client.post(
            "/api/requests",
            json={"description": "Help needed", "category": None, "area": "Bolton"},
        )
        assert resp.status_code == 400
        assert "category" in resp.json["error"].lower()

    def test_create_list_area_returns_400(self, client: FlaskClient):
        resp = client.post(
            "/api/requests",
            json={
                "description": "Help needed",
                "category": "welfare",
                "area": ["Bolton"],
            },
        )
        assert resp.status_code == 400
        assert "area" in resp.json["error"].lower()

    def test_create_description_too_long_returns_400(self, client: FlaskClient):
        """description must not exceed MAX_DESCRIPTION_LENGTH (500)."""
        long_desc = "x" * 501
        resp = client.post(
            "/api/requests",
            json={"description": long_desc, "category": "welfare", "area": "Bolton"},
        )
        assert resp.status_code == 400
        assert "description must be" in resp.json["error"].lower()

    def test_create_area_too_long_returns_400(self, client: FlaskClient):
        """area must not exceed MAX_AREA_LENGTH (80)."""
        long_area = "x" * 81
        resp = client.post(
            "/api/requests",
            json={
                "description": "Help needed",
                "category": "welfare",
                "area": long_area,
            },
        )
        assert resp.status_code == 400
        assert "area must be" in resp.json["error"].lower()

    def test_patch_description_too_long_returns_400(self, client: FlaskClient, staff_headers: dict[str, str]):
        """PATCH description length is also enforced."""
        create_resp = client.post(
            "/api/requests",
            json={"description": "Test", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]
        long_desc = "x" * 501
        resp = client.patch(f"/api/requests/{req_id}", json={"description": long_desc}, headers=staff_headers)
        assert resp.status_code == 400

    def test_patch_area_too_long_returns_400(self, client: FlaskClient, staff_headers: dict[str, str]):
        """PATCH area length is also enforced."""
        create_resp = client.post(
            "/api/requests",
            json={"description": "Test", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]
        long_area = "x" * 81
        resp = client.patch(f"/api/requests/{req_id}", json={"area": long_area}, headers=staff_headers)
        assert resp.status_code == 400

    def test_patch_non_string_description_returns_400(self, client: FlaskClient, staff_headers: dict[str, str]):
        """PATCH with non-string required field must be rejected."""
        create_resp = client.post(
            "/api/requests",
            json={"description": "Test", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]
        resp = client.patch(f"/api/requests/{req_id}", json={"description": 42}, headers=staff_headers)
        assert resp.status_code == 400

    def test_patch_non_string_area_returns_400(self, client: FlaskClient, staff_headers: dict[str, str]):
        """PATCH with non-string area must be rejected."""
        create_resp = client.post(
            "/api/requests",
            json={"description": "Test", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]
        resp = client.patch(f"/api/requests/{req_id}", json={"area": None}, headers=staff_headers)
        assert resp.status_code == 400

    def test_patch_two_phase_validation(self, client: FlaskClient, staff_headers: dict[str, str]):
        """PATCH must not partially mutate when a later field is invalid (Issue #1)."""
        create_resp = client.post(
            "/api/requests",
            json={"description": "Original", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]

        # description is valid, but priority is invalid — nothing should change.
        resp = client.patch(
            f"/api/requests/{req_id}",
            json={
                "description": "Updated",
                "priority": "urgent",  # invalid enum value
            },
            headers=staff_headers,
        )
        assert resp.status_code == 400

        # Verify the record was NOT mutated.
        get_resp = client.get(f"/api/requests/{req_id}", headers=staff_headers)
        assert get_resp.json["description"] == "Original"

    # --- AC item 2: Implement create endpoint that validates required fields

    def test_create_invalid_priority_returns_400(self, client: FlaskClient):
        resp = client.post(
            "/api/requests",
            json={
                "description": "Help needed",
                "category": "welfare",
                "area": "Bolton",
                "priority": "urgent",
            },
        )
        assert resp.status_code == 400
        assert "one of" in resp.json["error"].lower()

    def test_create_invalid_status_returns_400(self, client: FlaskClient):
        resp = client.post(
            "/api/requests",
            json={
                "description": "Help needed",
                "category": "welfare",
                "area": "Bolton",
                "status": "pending",
            },
        )
        assert resp.status_code == 400
        assert resp.json["error"] == "Cannot set status"

    def test_create_invalid_category_returns_400(self, client: FlaskClient):
        resp = client.post(
            "/api/requests",
            json={
                "description": "Help needed",
                "category": "emergency",
                "area": "Bolton",
            },
        )
        assert resp.status_code == 400

    def test_create_valid_all_fields_returns_201(self, client: FlaskClient):
        data = {
            "description": "Water assistance needed",
            "category": "welfare",
            "area": "Bolton",
            "priority": "high",
        }
        resp = client.post("/api/requests", json=data)
        assert resp.status_code == 201
        assert resp.json["status"] == "new"

    def test_create_non_json_body_returns_400(self, client: FlaskClient):
        resp = client.post(
            "/api/requests", data="not json", content_type="application/json"
        )
        assert resp.status_code == 400

    # --- AC item 3: Return a unique ID when a request is saved successfully

    def test_create_returns_unique_id(self, client: FlaskClient):
        data = {"description": "First request", "category": "welfare", "area": "Bolton"}
        resp1 = client.post("/api/requests", json=data)
        id1 = resp1.json["id"]

        data2 = {
            "description": "Second request",
            "category": "cooling",
            "area": "Manchester",
        }
        resp2 = client.post("/api/requests", json=data2)
        id2 = resp2.json["id"]

        assert isinstance(id1, int) and id1 > 0
        assert isinstance(id2, int) and id2 > 0
        assert id1 != id2

    def test_created_request_retrievable_by_id(
        self, client: FlaskClient, staff_headers: dict[str, str]
    ):
        data = {
            "description": "Retrievable request",
            "category": "medical",
            "area": "Liverpool",
        }
        create_resp = client.post("/api/requests", json=data)
        req_id = create_resp.json["id"]

        get_resp = client.get(f"/api/requests/{req_id}", headers=staff_headers)
        assert get_resp.status_code == 200
        assert get_resp.json["description"] == "Retrievable request"

    # --- AC item 4: Support welfare/practical-assistance records with status only

    def test_welfare_record_defaults(self, client: FlaskClient):
        """Minimal fields: description + category + area. Priority/status default."""
        data = {
            "description": "Water assistance needed",
            "category": "welfare",
            "area": "Bolton",
        }
        resp = client.post("/api/requests", json=data)
        assert resp.status_code == 201
        assert resp.json["priority"] == "medium"
        assert resp.json["status"] == "new"

    def test_practical_assistance_record_defaults(self, client: FlaskClient):
        data = {
            "description": "Need help with groceries",
            "category": "practical-assistance",
            "area": "Manchester",
        }
        resp = client.post("/api/requests", json=data)
        assert resp.status_code == 201
        assert resp.json["priority"] == "medium"
        assert resp.json["status"] == "new"

    def test_public_create_rejects_client_supplied_status(self, client: FlaskClient):
        data = {
            "description": "Elderly check needed",
            "category": "welfare",
            "area": "Bolton",
            "status": "completed",
        }
        resp = client.post("/api/requests", json=data)
        assert resp.status_code == 400
        assert resp.json["error"] == "Cannot set status"

    @pytest.mark.parametrize("status_value", ["new", "NEW", "", None, "completed"])
    def test_public_create_rejects_any_status_field(
        self, client: FlaskClient, status_value
    ):
        """Even 'new' / null / blank status must be set by the server, not the client."""
        resp = client.post(
            "/api/requests",
            json={
                "description": "Status must be server-owned",
                "category": "welfare",
                "area": "Bolton",
                "status": status_value,
            },
        )
        assert resp.status_code == 400
        assert resp.json["error"] == "Cannot set status"

    # --- AC item 5: Test valid create and invalid/missing-field cases

    def test_create_all_categories(self, client: FlaskClient):
        """Every allowed category should succeed."""
        for cat in ("welfare", "cooling", "practical-assistance", "medical"):
            resp = client.post(
                "/api/requests",
                json={"description": f"Test {cat}", "category": cat, "area": "Bolton"},
            )
            assert resp.status_code == 201

    @pytest.mark.parametrize(
        "field,value",
        [
            ("priority", "low"),
            ("priority", "medium"),
            ("priority", "high"),
            ("priority", "critical"),
        ],
    )
    def test_create_all_enum_values(
        self,
        client: FlaskClient,
        field: Literal["priority"],
        value: Literal["low", "medium", "high", "critical"],
    ):
        """Every allowed enum value for priority should succeed on create."""
        resp = client.post(
            "/api/requests",
            json={
                "description": f"{field.title()} {value}",
                "category": "welfare",
                "area": "Bolton",
                field: value,
            },
        )
        assert resp.status_code == 201

    def test_create_case_insensitive_enum(self, client: FlaskClient):
        """Enums should be case-insensitive (converted to lowercase)."""
        resp = client.post(
            "/api/requests",
            json={
                "description": "Case test",
                "category": "Welfare",
                "area": "Bolton",
                "priority": "HIGH",
            },
        )
        assert resp.status_code == 201
        assert resp.json["category"] == "welfare"
        assert resp.json["priority"] == "high"
        assert resp.json["status"] == "new"

    def test_create_trims_whitespace(self, client: FlaskClient):
        data = {
            "description": "  Trim me  ",
            "category": " welfare ",
            "area": " Bolton ",
        }
        resp = client.post("/api/requests", json=data)
        assert resp.status_code == 201
        assert resp.json["description"] == "Trim me"
        assert resp.json["category"] == "welfare"

# ======================================================================
# US04b — Update requests (Acceptance Criteria 1–4)
# ======================================================================

class TestUS04bUpdateRequests:
    """US04b: Implement update endpoint for existing request."""

    # --- AC item 1: Implement an update endpoint for an existing request

    def test_patch_single_field(self, client: FlaskClient, staff_headers: dict[str, str]):
        create_resp = client.post(
            "/api/requests",
            json={"description": "Original", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]

        resp = client.patch(f"/api/requests/{req_id}", json={"priority": "critical"}, headers=staff_headers)
        assert resp.status_code == 200
        assert resp.json["priority"] == "critical"

    def test_patch_multiple_fields(self, client: FlaskClient, staff_headers: dict[str, str]):
        create_resp = client.post(
            "/api/requests",
            json={"description": "Original", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]

        resp = client.patch(
            f"/api/requests/{req_id}",
            json={"priority": "high", "status": "in progress"},
            headers=staff_headers,
        )
        assert resp.status_code == 200
        assert resp.json["priority"] == "high"
        assert resp.json["status"] == "in progress"

    def test_patch_nonexistent_returns_404(self, client: FlaskClient, staff_headers: dict[str, str]):
        resp = client.patch("/api/requests/9999", json={"status": "new"}, headers=staff_headers)
        assert resp.status_code == 404

    # --- AC item 2: Persist the changed fields in the database

    def test_patch_status_persists(self, client: FlaskClient, staff_headers: dict[str, str]):
        create_resp = client.post(
            "/api/requests",
            json={
                "description": "Persist test",
                "category": "welfare",
                "area": "Bolton",
            },
        )
        req_id = create_resp.json["id"]

        client.patch(f"/api/requests/{req_id}", json={"status": "completed"}, headers=staff_headers)

        # Re-fetch from database via GET — confirms persistence.
        get_resp = client.get(f"/api/requests/{req_id}", headers=staff_headers)
        assert get_resp.status_code == 200
        assert get_resp.json["status"] == "completed"

    def test_patch_priority_persists(self, client: FlaskClient, staff_headers: dict[str, str]):
        create_resp = client.post(
            "/api/requests",
            json={
                "description": "Persist priority",
                "category": "cooling",
                "area": "Manchester",
            },
        )
        req_id = create_resp.json["id"]

        client.patch(f"/api/requests/{req_id}", json={"priority": "low"}, headers=staff_headers)

        get_resp = client.get(f"/api/requests/{req_id}", headers=staff_headers)
        assert get_resp.json["priority"] == "low"

    # --- AC item 3: Retrieve the request and confirm the update is visible

    def test_update_retrieval_round_trip(self, client: FlaskClient, staff_headers: dict[str, str]):
        """Full round-trip: create → patch → GET confirms all changes."""
        create_resp = client.post(
            "/api/requests",
            json={
                "description": "Round trip original",
                "category": "medical",
                "area": "Liverpool",
            },
        )
        req_id = create_resp.json["id"]

        # Patch several fields at once.
        client.patch(
            f"/api/requests/{req_id}",
            json={
                "description": "Updated description",
                "priority": "critical",
                "status": "in progress",
            },
            headers=staff_headers,
        )

        get_resp = client.get(f"/api/requests/{req_id}", headers=staff_headers)
        assert get_resp.status_code == 200
        assert get_resp.json["description"] == "Updated description"
        assert get_resp.json["priority"] == "critical"
        assert get_resp.json["status"] == "in progress"

    def test_patch_does_not_affect_other_fields(self, client: FlaskClient, staff_headers: dict[str, str]):
        """PATCH should only change supplied fields (partial update)."""
        create_resp = client.post(
            "/api/requests",
            json={
                "description": "Original desc",
                "category": "welfare",
                "area": "Bolton",
                "priority": "low",
            },
        )
        req_id = create_resp.json["id"]

        client.patch(f"/api/requests/{req_id}", json={"status": "completed"}, headers=staff_headers)

        get_resp = client.get(f"/api/requests/{req_id}", headers=staff_headers)
        assert get_resp.json["description"] == "Original desc"
        assert get_resp.json["category"] == "welfare"
        assert get_resp.json["area"] == "Bolton"
        assert get_resp.json["priority"] == "low"

    # --- AC item 4: Test the update path (and auth failure if already in scope)

    def test_patch_invalid_priority_returns_400(self, client: FlaskClient, staff_headers: dict[str, str]):
        create_resp = client.post(
            "/api/requests",
            json={"description": "Test", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]

        resp = client.patch(f"/api/requests/{req_id}", json={"priority": "urgent"}, headers=staff_headers)
        assert resp.status_code == 400

    def test_patch_invalid_status_returns_400(self, client: FlaskClient, staff_headers: dict[str, str]):
        create_resp = client.post(
            "/api/requests",
            json={"description": "Test", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]

        resp = client.patch(f"/api/requests/{req_id}", json={"status": "pending"}, headers=staff_headers)
        assert resp.status_code == 400

    def test_patch_invalid_category_returns_400(self, client: FlaskClient, staff_headers: dict[str, str]):
        create_resp = client.post(
            "/api/requests",
            json={"description": "Test", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]

        resp = client.patch(f"/api/requests/{req_id}", json={"category": "emergency"}, headers=staff_headers)
        assert resp.status_code == 400

    def test_patch_unknown_field_returns_400(self, client: FlaskClient, staff_headers: dict[str, str]):
        create_resp = client.post(
            "/api/requests",
            json={"description": "Test", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]

        resp = client.patch(f"/api/requests/{req_id}", json={"unknown_field": "value"}, headers=staff_headers)
        assert resp.status_code == 400
        assert "Cannot update" in resp.json["error"]

    def test_patch_empty_json_returns_400(self, client: FlaskClient, staff_headers: dict[str, str]):
        create_resp = client.post(
            "/api/requests",
            json={"description": "Test", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]

        resp = client.patch(f"/api/requests/{req_id}", json={}, headers=staff_headers)
        assert resp.status_code == 400

    def test_patch_empty_string_field_returns_400(self, client: FlaskClient, staff_headers: dict[str, str]):
        create_resp = client.post(
            "/api/requests",
            json={"description": "Test", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]

        resp = client.patch(f"/api/requests/{req_id}", json={"priority": ""}, headers=staff_headers)
        assert resp.status_code == 400

    def test_patch_case_insensitive_enum(self, client: FlaskClient, staff_headers: dict[str, str]):
        """PATCH enums should also be case-insensitive."""
        create_resp = client.post(
            "/api/requests",
            json={"description": "Test", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]

        resp = client.patch(f"/api/requests/{req_id}", json={"priority": "CRITICAL"}, headers=staff_headers)
        assert resp.status_code == 200
        assert resp.json["priority"] == "critical"

    def test_patch_description_and_area(self, client: FlaskClient, staff_headers: dict[str, str]):
        create_resp = client.post(
            "/api/requests",
            json={"description": "Old desc", "category": "welfare", "area": "Bolton"},
        )
        req_id = create_resp.json["id"]

        resp = client.patch(
            f"/api/requests/{req_id}",
            json={"description": "New desc", "area": "Manchester"},
            headers=staff_headers,
        )
        assert resp.status_code == 200
        assert resp.json["description"] == "New desc"
        assert resp.json["area"] == "Manchester"

# ======================================================================
# DELETE endpoint (Issue #7)
# ======================================================================

class TestDeleteRequests:
    """Regression tests for deleting support requests."""

    def test_delete_existing_returns_204(
        self, client: FlaskClient, staff_headers: dict[str, str]
    ):
        """Authorised staff can successfully delete a request."""
        response = client.post(
            "/api/requests",
            json={
                "description": "To delete",
                "category": "welfare",
                "area": "Bolton"
            }
        )
        assert response.status_code == 201
        request_id = response.json["id"]

        response = client.delete(
            f"/api/requests/{request_id}",
            headers=staff_headers
        )

        assert response.status_code == 204

    def test_delete_removes_from_database(
        self, client: FlaskClient, staff_headers: dict[str, str]
    ):
        """Deleted requests must no longer be retrievable."""
        response = client.post(
            "/api/requests",
            json={
                "description": "Gone soon",
                "category": "cooling",
                "area": "Manchester"
            }
        )
        assert response.status_code == 201
        request_id = response.json["id"]

        response = client.delete(
            f"/api/requests/{request_id}",
            headers=staff_headers
        )
        assert response.status_code == 204

        result = client.get(f"/api/requests/{request_id}", headers=staff_headers)
        assert result.status_code == 404

    def test_delete_nonexistent_returns_404(
        self, client: FlaskClient, staff_headers: dict[str, str]
    ):
        """Deleting a non-existent request returns HTTP 404."""
        response = client.delete(
            "/api/requests/9999",
            headers=staff_headers
        )

        assert response.status_code == 404

    def test_delete_removes_triage_drafts_so_ids_cannot_reuse_old_drafts(
        self, client: FlaskClient, staff_headers: dict[str, str]
    ):
        """Deleting a request also deletes its triage drafts in the same transaction."""
        from datetime import datetime, timezone

        from app import SupportRequest, TriageDraft, db

        created = client.post(
            "/api/requests",
            json={
                "description": "Draft cleanup on delete",
                "category": "cooling",
                "area": "Bolton",
            },
        )
        assert created.status_code == 201
        request_id = created.json["id"]
        now = datetime.now(timezone.utc)
        db.session.add(
            TriageDraft(
                request_id=request_id,
                summary="Old draft for deleted request",
                category="cooling",
                priority="high",
                rationale="Should not survive delete",
                support_option="cooling centre",
                incomplete=False,
                missing_fields_json="[]",
                status="pending_review",
                applied=False,
                simulated=True,
                is_live=False,
                created_at=now,
                updated_at=now,
            )
        )
        db.session.commit()

        deleted = client.delete(
            f"/api/requests/{request_id}",
            headers=staff_headers,
        )
        assert deleted.status_code == 204
        assert db.session.scalars(
            db.select(TriageDraft).where(TriageDraft.request_id == request_id)
        ).all() == []

        # SQLite may reuse the deleted id; a new request must not inherit the draft.
        replacement = client.post(
            "/api/requests",
            json={
                "description": "Replacement after delete",
                "category": "welfare",
                "area": "Bolton",
            },
        )
        assert replacement.status_code == 201
        new_id = replacement.json["id"]
        assert db.session.get(SupportRequest, new_id) is not None
        assert db.session.scalars(
            db.select(TriageDraft).where(TriageDraft.request_id == new_id)
        ).all() == []

    def test_delete_releases_confirmed_booking_capacity(
        self, client: FlaskClient, staff_headers: dict[str, str]
    ):
        """Deleting a request restores centre spaces and removes its bookings."""
        from app import Booking, CoolingCentre, db

        created = client.post(
            "/api/requests",
            json={
                "description": "Needs cooling then delete",
                "category": "cooling",
                "area": "Bolton",
            },
        )
        assert created.status_code == 201
        request_id = created.json["id"]

        centre = CoolingCentre(
            name="Delete Hall",
            area="Bolton",
            capacity=10,
            spaces_available=10,
            status="open",
        )
        db.session.add(centre)
        db.session.flush()
        db.session.add(
            Booking(
                request_id=request_id,
                centre_id=centre.id,
                booking_date="2030-07-01",
                booking_time="10:00",
                spaces_required=3,
                status="confirmed",
            )
        )
        centre.spaces_available = 7
        db.session.commit()
        centre_id = centre.id

        deleted = client.delete(
            f"/api/requests/{request_id}",
            headers=staff_headers,
        )
        assert deleted.status_code == 204

        refreshed = db.session.get(CoolingCentre, centre_id)
        assert refreshed.spaces_available == 10
        assert db.session.scalars(
            db.select(Booking).where(Booking.request_id == request_id)
        ).all() == []

    def test_delete_removes_non_confirmed_bookings_without_restoring_capacity(
        self, client: FlaskClient, staff_headers: dict[str, str]
    ):
        """Cancelled/demo bookings are removed as orphans but do not free spaces."""
        from app import Booking, CoolingCentre, SupportRequest, db

        created = client.post(
            "/api/requests",
            json={
                "description": "Cancelled booking cleanup",
                "category": "cooling",
                "area": "Bolton",
            },
        )
        request_id = created.json["id"]
        centre = CoolingCentre(
            name="Cancel Hall",
            area="Bolton",
            capacity=10,
            spaces_available=6,
            status="open",
        )
        db.session.add(centre)
        db.session.flush()
        db.session.add(
            Booking(
                request_id=request_id,
                centre_id=centre.id,
                booking_date="2030-07-02",
                booking_time="11:00",
                spaces_required=2,
                status="cancelled",
            )
        )
        db.session.commit()
        centre_id = centre.id

        deleted = client.delete(
            f"/api/requests/{request_id}",
            headers=staff_headers,
        )
        assert deleted.status_code == 204
        assert db.session.get(CoolingCentre, centre_id).spaces_available == 6
        assert db.session.get(SupportRequest, request_id) is None
        assert db.session.scalars(
            db.select(Booking).where(Booking.request_id == request_id)
        ).all() == []

    def test_delete_releases_only_confirmed_when_mixed_bookings_exist(
        self, client: FlaskClient, staff_headers: dict[str, str]
    ):
        """Confirmed bookings restore capacity; cancelled ones are only deleted."""
        from app import Booking, CoolingCentre, db

        created = client.post(
            "/api/requests",
            json={
                "description": "Mixed booking delete",
                "category": "cooling",
                "area": "Bolton",
            },
        )
        request_id = created.json["id"]
        centre = CoolingCentre(
            name="Mixed Hall",
            area="Bolton",
            capacity=12,
            spaces_available=7,
            status="open",
        )
        db.session.add(centre)
        db.session.flush()
        db.session.add_all(
            [
                Booking(
                    request_id=request_id,
                    centre_id=centre.id,
                    booking_date="2030-07-03",
                    booking_time="09:00",
                    spaces_required=3,
                    status="confirmed",
                ),
                Booking(
                    request_id=request_id,
                    centre_id=centre.id,
                    booking_date="2030-07-03",
                    booking_time="14:00",
                    spaces_required=2,
                    status="cancelled",
                ),
            ]
        )
        db.session.commit()
        centre_id = centre.id

        deleted = client.delete(
            f"/api/requests/{request_id}",
            headers=staff_headers,
        )
        assert deleted.status_code == 204
        assert db.session.get(CoolingCentre, centre_id).spaces_available == 10
        assert db.session.scalars(
            db.select(Booking).where(Booking.request_id == request_id)
        ).all() == []

    def test_delete_aborts_when_confirmed_booking_capacity_is_inconsistent(
        self, client: FlaskClient, staff_headers: dict[str, str]
    ):
        """Do not delete the request if restoring capacity would overflow the centre."""
        from app import Booking, CoolingCentre, SupportRequest, db

        created = client.post(
            "/api/requests",
            json={
                "description": "Inconsistent capacity delete",
                "category": "cooling",
                "area": "Bolton",
            },
        )
        request_id = created.json["id"]
        centre = CoolingCentre(
            name="Overflow Hall",
            area="Bolton",
            capacity=10,
            spaces_available=10,
            status="open",
        )
        db.session.add(centre)
        db.session.flush()
        db.session.add(
            Booking(
                request_id=request_id,
                centre_id=centre.id,
                booking_date="2030-07-04",
                booking_time="16:00",
                spaces_required=3,
                status="confirmed",
            )
        )
        db.session.commit()
        centre_id = centre.id

        deleted = client.delete(
            f"/api/requests/{request_id}",
            headers=staff_headers,
        )
        assert deleted.status_code == 409
        assert "capacity is inconsistent" in deleted.json["error"]
        assert db.session.get(SupportRequest, request_id) is not None
        assert db.session.get(CoolingCentre, centre_id).spaces_available == 10
        assert len(
            db.session.scalars(
                db.select(Booking).where(Booking.request_id == request_id)
            ).all()
        ) == 1


# ======================================================================
# Environment configuration
# ======================================================================

class TestPortEnvironmentVariable:
    """Tests for selecting the Flask port from the PORT variable."""

    def test_port_defaults_to_5000(self, monkeypatch: pytest.MonkeyPatch):
        from app import get_port

        monkeypatch.delenv("PORT", raising=False)
        assert get_port() == 5000

    def test_port_uses_environment_value(self, monkeypatch: pytest.MonkeyPatch):
        from app import get_port

        monkeypatch.setenv("PORT", "5001")
        assert get_port() == 5001

    @pytest.mark.parametrize("value", ["not-a-port", "", "12.5"])
    def test_port_rejects_non_integer_values(self, monkeypatch: pytest.MonkeyPatch, value: Literal['not-a-port'] | Literal[''] | Literal['12.5']):
        from app import get_port

        monkeypatch.setenv("PORT", value)
        with pytest.raises(ValueError, match="must be an integer"):
            get_port()

    @pytest.mark.parametrize("value", ["0", "65536", "-1"])
    def test_port_rejects_out_of_range_values(self, monkeypatch: pytest.MonkeyPatch, value: Literal['0'] | Literal['65536'] | Literal['-1']):
        from app import get_port

        monkeypatch.setenv("PORT", value)
        with pytest.raises(ValueError, match="between 1 and 65535"):
            get_port()
