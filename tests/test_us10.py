"""US10 - Failure and security safeguards

Acceptance Criteria:
    AC1: Staff can book cooling spaces when the LLM adapter is not configured for live mode.
    AC2: The dashboard notifies staff when adapter status is mock or unavailable.
    AC3: Manual bookings are processed with the same validation rules as AI-assisted bookings.
    AC4: Booking mode status reflects a later transition to live adapter configuration.

Definition of Done:
    Booking operations remain staff-managed and do not call the LLM. The mode value is an
    adapter configuration hint, not runtime provider health. Bookings retain normal validation
    rules, preserve existing records and provide clear errors through configuration changes.
"""

from unittest.mock import MagicMock, patch

import pytest

from app import Booking, CoolingCentre, SupportRequest, db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def support_request(client):
    """Create a support request that can be booked."""
    record = SupportRequest(
        description="Test booking request",
        category="cooling",
        area="Bolton",
        priority="medium",
        status="new",
    )
    db.session.add(record)
    db.session.commit()
    return record


@pytest.fixture
def cooling_centre(client):
    """Create a cooling centre with available spaces."""
    centre = CoolingCentre(
        name="Town Hall",
        area="Bolton",
        capacity=10,
        spaces_available=5,
        status="open",
    )
    db.session.add(centre)
    db.session.commit()
    return centre


# ---------------------------------------------------------------------------
# AC1: Manual booking when AI is unavailable
# ---------------------------------------------------------------------------


class TestAC1ManualBookingWhenAIUnavailable:
    """Manual bookings remain available when live AI is not configured."""

    def test_manual_booking_succeeds_when_ai_is_down(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """Bookings remain available when AI is configured for mock mode (AC1)."""
        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.public_status.return_value = {"mode": "mock"}
            mock_get.return_value = mock_adapter

            resp = client.post(
                "/api/bookings",
                headers=staff_headers,
                json={
                    "request_id": support_request.id,
                    "centre_id": cooling_centre.id,
                    "booking_date": "2025-07-15",
                    "booking_time": "14:00",
                    "spaces_required": 2,
                },
            )

        assert resp.status_code == 201
        data = resp.get_json()
        assert data["request_id"] == support_request.id
        assert data["centre_id"] == cooling_centre.id
        assert data["status"] == "confirmed"
        assert data["mode"] == "manual"
        mock_adapter.generate.assert_not_called()

    def test_manual_booking_mode_flag_in_response(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """Booking response reports manual mode for non-live AI configuration."""
        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.public_status.return_value = {"mode": "mock"}
            mock_get.return_value = mock_adapter

            resp = client.post(
                "/api/bookings",
                headers=staff_headers,
                json={
                    "request_id": support_request.id,
                    "centre_id": cooling_centre.id,
                    "booking_date": "2025-07-15",
                    "booking_time": "14:00",
                    "spaces_required": 1,
                },
            )

        assert resp.status_code == 201
        data = resp.get_json()
        assert data["mode"] == "manual"
        mock_adapter.generate.assert_not_called()

    def test_booking_still_reduces_centre_capacity(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """Manual booking still correctly reduces centre capacity (AC1)."""
        initial_spaces = cooling_centre.spaces_available

        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.public_status.return_value = {"mode": "mock"}
            mock_get.return_value = mock_adapter

            response = client.post(
                "/api/bookings",
                headers=staff_headers,
                json={
                    "request_id": support_request.id,
                    "centre_id": cooling_centre.id,
                    "booking_date": "2025-07-15",
                    "booking_time": "14:00",
                    "spaces_required": 3,
                },
            )

        # Refresh and check capacity was reduced
        db.session.refresh(cooling_centre)
        assert response.status_code == 201
        assert cooling_centre.spaces_available == initial_spaces - 3


# ---------------------------------------------------------------------------
# AC2: Staff notification when AI is down
# ---------------------------------------------------------------------------


class TestAC2StaffNotificationWhenAIDown:
    """The API reports the adapter configuration used for the dashboard notice."""

    def test_ai_status_endpoint_reports_mock_configuration(self, client):
        """GET /api/llm/status reports mock configuration (AC2)."""
        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.public_status.return_value = {
                "provider": "mock",
                "mode": "mock",
                "model": "mock",
                "configured": True,
                "allow_external": False,
            }
            mock_get.return_value = mock_adapter

            resp = client.get("/api/llm/status")

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["mode"] == "mock"

    def test_booking_response_reports_manual_mode_for_mock_configuration(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """API exposes the status hint used by the dashboard notification (AC2)."""
        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.public_status.return_value = {"mode": "mock"}
            mock_get.return_value = mock_adapter

            resp = client.post(
                "/api/bookings",
                headers=staff_headers,
                json={
                    "request_id": support_request.id,
                    "centre_id": cooling_centre.id,
                    "booking_date": "2025-07-15",
                    "booking_time": "14:00",
                    "spaces_required": 1,
                },
            )

        assert resp.status_code == 201
        data = resp.get_json()
        assert data["mode"] == "manual"

    def test_triage_response_indicates_fallback_mode(
        self, client, staff_headers, support_request
    ):
        """Triage endpoint returns fallback info when AI is unavailable (AC2)."""
        with patch("triage.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.public_status.return_value = {
                "provider": "mock",
                "mode": "mock",
                "model": "mock",
                "configured": True,
                "allow_external": False,
            }

            def mock_generate(prompt):
                return {
                    "text": "{}",
                    "provider": "mock",
                    "mode": "mock",
                    "model": "mock",
                    "simulated": True,
                    "is_live": False,
                    "fallback_reason": "service_unavailable",
                }

            mock_adapter.generate.side_effect = mock_generate
            mock_get.return_value = mock_adapter

            resp = client.post(
                f"/api/requests/{support_request.id}/triage",
                headers=staff_headers,
            )

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["mode"] == "mock"


# ---------------------------------------------------------------------------
# AC3: Same validation rules for manual and AI-assisted bookings
# ---------------------------------------------------------------------------


class TestAC3SameValidationRules:
    """Manual bookings are processed with the same validation rules as AI-assisted bookings."""

    def test_manual_booking_validates_request_id_type(self, client, staff_headers):
        """Invalid request_id type is rejected in manual mode (AC3)."""
        resp = client.post(
            "/api/bookings",
            headers=staff_headers,
            json={
                "request_id": "not_a_number",
                "centre_id": 1,
                "booking_date": "2025-07-15",
                "booking_time": "14:00",
                "spaces_required": 1,
            },
        )

        assert resp.status_code == 400
        data = resp.get_json()
        assert "error" in data

    def test_manual_booking_validates_centre_id_type(self, client, staff_headers):
        """Invalid centre_id type is rejected in manual mode (AC3)."""
        resp = client.post(
            "/api/bookings",
            headers=staff_headers,
            json={
                "request_id": 1,
                "centre_id": "not_a_number",
                "booking_date": "2025-07-15",
                "booking_time": "14:00",
                "spaces_required": 1,
            },
        )

        assert resp.status_code == 400
        data = resp.get_json()
        assert "error" in data

    def test_manual_booking_validates_spaces_required(self, client, staff_headers):
        """Invalid spaces_required is rejected in manual mode (AC3)."""
        resp = client.post(
            "/api/bookings",
            headers=staff_headers,
            json={
                "request_id": 1,
                "centre_id": 1,
                "booking_date": "2025-07-15",
                "booking_time": "14:00",
                "spaces_required": -1,
            },
        )

        assert resp.status_code == 400
        data = resp.get_json()
        assert "error" in data

    def test_manual_booking_validates_missing_fields(self, client, staff_headers):
        """Missing booking fields are rejected in manual mode (AC3)."""
        resp = client.post(
            "/api/bookings",
            headers=staff_headers,
            json={
                "request_id": 1,
                # missing centre_id, booking_date, booking_time, spaces_required
            },
        )

        assert resp.status_code == 400
        data = resp.get_json()
        assert "error" in data

    def test_manual_booking_rejects_non_existent_request(
        self, client, staff_headers, cooling_centre
    ):
        """Non-existent request_id is rejected in manual mode (AC3)."""
        resp = client.post(
            "/api/bookings",
            headers=staff_headers,
            json={
                "request_id": 99999,
                "centre_id": cooling_centre.id,
                "booking_date": "2025-07-15",
                "booking_time": "14:00",
                "spaces_required": 1,
            },
        )

        assert resp.status_code == 404
        data = resp.get_json()
        assert "error" in data

    def test_manual_booking_rejects_non_existent_centre(
        self, client, staff_headers, support_request
    ):
        """Non-existent centre_id is rejected in manual mode (AC3)."""
        resp = client.post(
            "/api/bookings",
            headers=staff_headers,
            json={
                "request_id": support_request.id,
                "centre_id": 99999,
                "booking_date": "2025-07-15",
                "booking_time": "14:00",
                "spaces_required": 1,
            },
        )

        assert resp.status_code == 404
        data = resp.get_json()
        assert "error" in data

    def test_manual_booking_rejects_closed_centre(
        self, client, staff_headers, support_request
    ):
        """Closed centre is rejected even in manual mode (AC3)."""
        centre = CoolingCentre(
            name="Closed Hall",
            area="Bolton",
            capacity=10,
            spaces_available=5,
            status="closed",
        )
        db.session.add(centre)
        db.session.commit()

        resp = client.post(
            "/api/bookings",
            headers=staff_headers,
            json={
                "request_id": support_request.id,
                "centre_id": centre.id,
                "booking_date": "2025-07-15",
                "booking_time": "14:00",
                "spaces_required": 1,
            },
        )

        assert resp.status_code == 409
        data = resp.get_json()
        assert "error" in data

    def test_manual_booking_rejects_insufficient_capacity(
        self, client, staff_headers, support_request
    ):
        """Insufficient capacity is rejected even in manual mode (AC3)."""
        centre = CoolingCentre(
            name="Small Room",
            area="Bolton",
            capacity=5,
            spaces_available=2,
            status="open",
        )
        db.session.add(centre)
        db.session.commit()

        resp = client.post(
            "/api/bookings",
            headers=staff_headers,
            json={
                "request_id": support_request.id,
                "centre_id": centre.id,
                "booking_date": "2025-07-15",
                "booking_time": "14:00",
                "spaces_required": 5,
            },
        )

        assert resp.status_code == 409
        data = resp.get_json()
        assert "error" in data

    def test_manual_booking_requires_auth(self, client):
        """Unauthenticated requests to booking endpoint are rejected (AC3)."""
        resp = client.post(
            "/api/bookings",
            json={
                "request_id": 1,
                "centre_id": 1,
                "booking_date": "2025-07-15",
                "booking_time": "14:00",
                "spaces_required": 1,
            },
        )

        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# AC4: Mode reflects adapter configuration recovery
# ---------------------------------------------------------------------------


class TestAC4AutomaticRecovery:
    """Mode follows actual adapter outcomes, not live-provider configuration alone."""

    def test_live_failure_manual_booking_validation_and_recovery(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """A failed live call activates manual mode until a live call succeeds."""
        from llm_adapter import LlmAdapter, LlmConfig

        adapter = LlmAdapter(
            LlmConfig(
                provider="openai",
                api_key="test-key",
                allow_external=True,
            )
        )
        failed_response = MagicMock(status_code=503)
        recovered_response = MagicMock(status_code=200)
        recovered_response.json.return_value = {
            "choices": [{"message": {"content": "Recovered test response."}}]
        }

        with (
            patch("llm_adapter.get_adapter", return_value=adapter),
            patch("app.controllers.llm_bp.get_adapter", return_value=adapter),
            patch(
                "llm_adapter.requests.post",
                side_effect=[failed_response, recovered_response],
            ) as mock_post,
        ):
            failed_generation = client.post(
                "/api/llm/generate",
                headers=staff_headers,
                json={"prompt": "Fictional provider availability check"},
            )
            failed_status = client.get("/api/llm/status").get_json()

            invalid = client.post(
                "/api/bookings",
                headers=staff_headers,
                json={
                    "request_id": support_request.id,
                    "centre_id": cooling_centre.id,
                    "booking_date": "2025-07-15",
                    "booking_time": "14:00",
                    "spaces_required": 0,
                },
            )

            manual_booking = client.post(
                "/api/bookings",
                headers=staff_headers,
                json={
                    "request_id": support_request.id,
                    "centre_id": cooling_centre.id,
                    "booking_date": "2025-07-15",
                    "booking_time": "14:00",
                    "spaces_required": 1,
                },
            )
            recovered_generation = client.post(
                "/api/llm/generate",
                headers=staff_headers,
                json={"prompt": "Fictional recovery check"},
            )
            recovered_status = client.get("/api/llm/status").get_json()
            recovered_booking = client.post(
                "/api/bookings",
                headers=staff_headers,
                json={
                    "request_id": support_request.id,
                    "centre_id": cooling_centre.id,
                    "booking_date": "2025-07-15",
                    "booking_time": "14:00",
                    "spaces_required": 1,
                },
            )

        assert failed_generation.status_code == 200
        assert failed_generation.get_json()["mode"] == "mock"
        assert failed_status["availability"] == "unavailable"
        assert invalid.status_code == 400
        assert manual_booking.status_code == 201
        assert manual_booking.get_json()["mode"] == "manual"
        assert recovered_generation.status_code == 200
        assert recovered_generation.get_json()["mode"] == "live"
        assert recovered_status["availability"] == "available"
        assert recovered_booking.status_code == 201
        assert recovered_booking.get_json()["mode"] == "normal"
        assert mock_post.call_count == 2

    def test_booking_stays_available_if_status_check_raises(
        self, client, staff_headers, support_request, cooling_centre
    ):
        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.public_status.side_effect = RuntimeError("status unavailable")
            mock_get.return_value = mock_adapter

            response = client.post(
                "/api/bookings",
                headers=staff_headers,
                json={
                    "request_id": support_request.id,
                    "centre_id": cooling_centre.id,
                    "booking_date": "2025-07-15",
                    "booking_time": "14:00",
                    "spaces_required": 1,
                },
            )

        assert response.status_code == 201
        assert response.get_json()["mode"] == "manual"

    def test_triage_resumes_normal_operation_after_recovery(
        self, client, staff_headers, support_request
    ):
        """Triage resumes normal operation after AI recovery (AC4)."""
        with patch("triage.get_adapter") as mock_get:
            mock_adapter = MagicMock()

            def mock_generate(prompt):
                return {
                    "text": '{"summary":"Recovered triage","category":"cooling","priority":"medium","rationale":"Service recovered.","support_option":"Offer booking at a nearby cooling centre"}',
                    "provider": "openai",
                    "mode": "live",
                    "model": "gpt-4o-mini",
                    "simulated": False,
                    "is_live": True,
                }

            mock_adapter.generate.side_effect = mock_generate
            mock_get.return_value = mock_adapter

            resp = client.post(
                f"/api/requests/{support_request.id}/triage",
                headers=staff_headers,
            )

        assert resp.status_code == 200
        data = resp.get_json()
        # Should indicate live mode after recovery
        assert data["mode"] == "live"


# ---------------------------------------------------------------------------
# General: Records preserved during failure scenarios
# ---------------------------------------------------------------------------


class TestRecordsPreservedDuringFailure:
    """Existing records are preserved and unchanged during AI failures."""

    def test_existing_requests_unchanged_after_mock_triage(
        self, client, staff_headers, support_request
    ):
        """Support requests remain intact when triage returns a mock fallback."""
        original_description = support_request.description
        original_category = support_request.category

        with patch("triage.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.generate.return_value = {
                "text": '{"summary":"Manual fallback","category":"cooling","priority":"medium","rationale":"Mock fallback.","support_option":"Review manually"}',
                "provider": "mock",
                "mode": "mock",
                "model": "mock",
                "simulated": True,
                "is_live": False,
                "fallback_reason": "service_unavailable",
            }
            mock_get.return_value = mock_adapter

            # Attempt triage (will fail)
            client.post(
                f"/api/requests/{support_request.id}/triage",
                headers=staff_headers,
            )

        db.session.refresh(support_request)
        assert support_request.description == original_description
        assert support_request.category == original_category

    def test_existing_bookings_unchanged_during_manual_booking(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """Creating a manual booking leaves existing bookings intact (DoD)."""
        # Create an existing booking
        existing_booking = Booking(
            request_id=support_request.id,
            centre_id=cooling_centre.id,
            booking_date="2025-07-14",
            booking_time="10:00",
            spaces_required=1,
            status="confirmed",
        )
        db.session.add(existing_booking)
        db.session.commit()

        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.public_status.return_value = {"mode": "mock"}
            mock_get.return_value = mock_adapter

            response = client.post(
                "/api/bookings",
                headers=staff_headers,
                json={
                    "request_id": support_request.id,
                    "centre_id": cooling_centre.id,
                    "booking_date": "2025-07-15",
                    "booking_time": "14:00",
                    "spaces_required": 1,
                },
            )

        # Refresh and verify existing booking is unchanged
        assert response.status_code == 201
        assert response.get_json()["mode"] == "manual"
        mock_adapter.generate.assert_not_called()
        db.session.refresh(existing_booking)
        assert existing_booking.status == "confirmed"
        assert existing_booking.spaces_required == 1

    def test_centre_capacity_preserved_when_ai_is_mock_configured(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """Manual bookings preserve the centre's capacity integrity (DoD)."""
        initial_spaces = cooling_centre.spaces_available

        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.public_status.return_value = {"mode": "mock"}
            mock_get.return_value = mock_adapter

            response = client.post(
                "/api/bookings",
                headers=staff_headers,
                json={
                    "request_id": support_request.id,
                    "centre_id": cooling_centre.id,
                    "booking_date": "2025-07-15",
                    "booking_time": "14:00",
                    "spaces_required": 2,
                },
            )

        db.session.refresh(cooling_centre)
        assert response.status_code == 201
        assert response.get_json()["mode"] == "manual"
        mock_adapter.generate.assert_not_called()
        assert cooling_centre.spaces_available == initial_spaces - 2
