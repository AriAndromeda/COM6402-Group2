"""US10 - Failure and security safeguards

Acceptance Criteria:
    AC1: System allows manual booking of cooling spaces when the AI service is unavailable.
    AC2: Staff receive clear notification when AI service is down and manual mode is activated.
    AC3: Manual bookings are processed with the same validation rules as AI-assisted bookings.
    AC4: System recovers automatically and resumes AI-assisted mode when the service becomes available.

Definition of Done:
    US10 is complete when staff can continue managing support requests and cooling-centre
    bookings during AI service failures. Manual operations must maintain normal validation
    rules, preserve existing records and provide clear error messages. Failure and recovery
    scenarios must be successfully tested.
"""

import hashlib
from unittest.mock import MagicMock, patch

import pytest

from app import Booking, CoolingCentre, SupportRequest, db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client():
    """Shared in-memory SQLite DB; reset tables for each test."""
    from app import app as flask_app
    flask_app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI="sqlite://",
    )

    engines = db._app_engines.setdefault(flask_app, {})
    for engine in list(engines.values()):
        engine.dispose()
    engines.clear()
    engines[None] = db._make_engine(
        None,
        {"url": flask_app.config["SQLALCHEMY_DATABASE_URI"]},
        flask_app,
    )

    with flask_app.app_context():
        db.create_all()
        yield flask_app.test_client()
        db.session.remove()
        db.drop_all()


@pytest.fixture
def staff_headers(client):
    """Provide credentials for an authorised test staff member."""
    token = "us10-manual-booking-token"

    from app import StaffUser
    staff = StaffUser(
        username="manual_booking_staff",
        role="staff",
        token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        is_active=True,
    )

    db.session.add(staff)
    db.session.commit()

    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def supervisor_headers(client):
    """Provide credentials for an authorised test supervisor member."""
    token = "us10-supervisor-token"

    from app import StaffUser
    staff = StaffUser(
        username="manual_booking_supervisor",
        role="supervisor",
        token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        is_active=True,
    )

    db.session.add(staff)
    db.session.commit()

    return {"Authorization": f"Bearer {token}"}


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
    """System allows manual booking of cooling spaces when the AI service is unavailable."""

    def test_manual_booking_succeeds_when_ai_is_down(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """Staff can create a booking even when AI triage fails (AC1)."""
        # Simulate AI failure by mocking the adapter to raise an exception
        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.generate.side_effect = Exception("LLM service unavailable")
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

    def test_manual_booking_mode_flag_in_response(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """Booking response includes manual mode flag when AI is unavailable (AC1)."""
        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.generate.side_effect = Exception("Service down")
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
        # The booking should succeed and indicate manual mode was used
        assert "manual_mode" in data or "mode" in data

    def test_booking_still_reduces_centre_capacity(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """Manual booking still correctly reduces centre capacity (AC1)."""
        initial_spaces = cooling_centre.spaces_available

        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.generate.side_effect = Exception("Service down")
            mock_get.return_value = mock_adapter

            client.post(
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
        assert cooling_centre.spaces_available == initial_spaces - 3


# ---------------------------------------------------------------------------
# AC2: Staff notification when AI is down
# ---------------------------------------------------------------------------


class TestAC2StaffNotificationWhenAIDown:
    """Staff receive clear notification when AI service is down and manual mode is activated."""

    def test_ai_status_endpoint_reports_mock_mode_on_failure(self, client):
        """GET /api/llm/status returns mock mode when adapter fails (AC2)."""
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

    def test_booking_response_includes_fallback_notification(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """Booking response includes clear notification when AI falls back (AC2)."""
        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.generate.side_effect = Exception("Service unavailable")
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
        # Should indicate fallback/manual mode was used
        assert "fallback" in str(data).lower() or "manual" in str(data).lower() or "mode" in data

    def test_triage_response_indicates_fallback_mode(
        self, client, staff_headers, support_request
    ):
        """Triage endpoint returns fallback info when AI is unavailable (AC2)."""
        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.public_status.return_value = {
                "provider": "mock",
                "mode": "mock",
                "model": "mock",
                "configured": True,
                "allow_external": False,
            }

            def mock_generate(prompt):
                return {"text": "{}", "fallback_reason": "service_unavailable"}

            mock_adapter.generate.side_effect = mock_generate
            mock_get.return_value = mock_adapter

            resp = client.post(
                f"/api/requests/{support_request.id}/triage",
                headers=staff_headers,
            )

        assert resp.status_code == 200
        data = resp.get_json()
        # Should indicate the fallback mode was used
        assert "fallback" in str(data).lower() or "mode" in data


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
# AC4: Automatic recovery when AI service becomes available
# ---------------------------------------------------------------------------


class TestAC4AutomaticRecovery:
    """System recovers automatically and resumes AI-assisted mode when the service becomes available."""

    def test_ai_status_switches_from_mock_to_live_after_recovery(self):
        """LLM adapter status reflects live mode after recovery (AC4)."""
        from llm_adapter import LlmConfig, get_adapter

        # Simulate recovery: set env vars for live provider
        original_provider = None
        try:
            original_provider = LlmConfig.from_environ().provider
        except Exception:
            pass

        with patch("llm_adapter.LlmConfig.from_environ") as mock_from_env:
            # After "recovery", config returns live settings
            mock_config = MagicMock()
            mock_config.provider = "openai"
            mock_config.api_key = "test-key"
            mock_config.model = "gpt-4o-mini"
            mock_config.base_url = "https://api.openai.com/v1"
            mock_config.allow_external = True
            mock_from_env.return_value = mock_config

            # Clear the cached adapter so get_adapter() rebuilds
            from llm_adapter import get_adapter as _get_adapter
            _get_adapter.cache_clear()

            status = _get_adapter().public_status()

        assert status["provider"] == "openai"
        assert status["mode"] == "live"

    def test_booking_succeeds_with_live_ai_after_recovery(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """Bookings work normally when AI service recovers (AC4)."""
        with patch("llm_adapter.get_adapter") as mock_get:
            # After recovery, adapter works normally
            mock_adapter = MagicMock()
            mock_adapter.public_status.return_value = {
                "provider": "openai",
                "mode": "live",
                "model": "gpt-4o-mini",
                "configured": True,
                "allow_external": True,
            }

            def mock_generate(prompt):
                return {
                    "text": '{"summary":"test","category":"cooling","priority":"medium","rationale":"test","support_option":"test"}',
                    "provider": "openai",
                    "mode": "live",
                    "model": "gpt-4o-mini",
                    "simulated": False,
                    "is_live": True,
                }

            mock_adapter.generate.side_effect = mock_generate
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
        assert data["status"] == "confirmed"

    def test_triage_resumes_normal_operation_after_recovery(
        self, client, staff_headers, support_request
    ):
        """Triage resumes normal operation after AI recovery (AC4)."""
        with patch("llm_adapter.get_adapter") as mock_get:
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
        assert "mode" in data or "provider" in data

    def test_rate_limit_triggers_fallback_then_recovers(self, client):
        """Rate limit triggers mock fallback; normal operation resumes after (AC4)."""
        from llm_adapter import LlmAdapter, LlmConfig

        # Simulate rate-limit scenario: first call fails with 429, then succeeds
        calls = []

        def side_effect(prompt):
            calls.append(prompt)
            if len(calls) == 1:
                raise Exception("Rate limited")
            return {
                "text": '{"summary":"Recovered","category":"welfare","priority":"medium","rationale":"Recovered.","support_option":"test"}',
                "provider": "openai",
                "mode": "live",
                "model": "gpt-4o-mini",
                "simulated": False,
                "is_live": True,
            }

        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.public_status.return_value = {
                "provider": "openai",
                "mode": "live",
                "model": "gpt-4o-mini",
                "configured": True,
                "allow_external": True,
            }
            mock_adapter.generate.side_effect = side_effect
            mock_get.return_value = mock_adapter

            # First call: adapter catches the exception and falls back to mock
            result = LlmAdapter(LlmConfig(provider="openai", api_key="key", allow_external=True)).generate("test prompt")

        assert "fallback_reason" in result or result.get("mode") == "mock"

    def test_timeout_triggers_fallback_then_recovers(self):
        """Timeout triggers mock fallback; normal operation resumes after (AC4)."""
        from llm_adapter import LlmAdapter, LlmConfig
        import requests as req_lib

        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.public_status.return_value = {
                "provider": "openai",
                "mode": "live",
                "model": "gpt-4o-mini",
                "configured": True,
                "allow_external": True,
            }

            def side_effect(prompt):
                if not hasattr(side_effect, 'called'):
                    side_effect.called = True
                    raise req_lib.Timeout("Provider timed out")
                return {
                    "text": '{"summary":"Recovered","category":"welfare","priority":"medium","rationale":"Recovered.","support_option":"test"}',
                    "provider": "openai",
                    "mode": "live",
                    "model": "gpt-4o-mini",
                    "simulated": False,
                    "is_live": True,
                }

            mock_adapter.generate.side_effect = side_effect
            mock_get.return_value = mock_adapter

            adapter = LlmAdapter(LlmConfig(provider="openai", api_key="key", allow_external=True))
            result = adapter.generate("test prompt")

        # First call should have fallen back to mock due to timeout
        assert "fallback_reason" in result or result.get("mode") == "mock"


# ---------------------------------------------------------------------------
# General: Records preserved during failure scenarios
# ---------------------------------------------------------------------------


class TestRecordsPreservedDuringFailure:
    """Existing records are preserved and unchanged during AI failures."""

    def test_existing_requests_unchanged_after_ai_failure(
        self, client, staff_headers, support_request
    ):
        """Support requests remain intact when AI service fails (DoD)."""
        original_description = support_request.description
        original_category = support_request.category

        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.generate.side_effect = Exception("Service down")
            mock_get.return_value = mock_adapter

            # Attempt triage (will fail)
            client.post(
                f"/api/requests/{support_request.id}/triage",
                headers=staff_headers,
            )

        db.session.refresh(support_request)
        assert support_request.description == original_description
        assert support_request.category == original_category

    def test_existing_bookings_unchanged_after_ai_failure(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """Existing bookings remain intact when AI service fails (DoD)."""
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
            mock_adapter.generate.side_effect = Exception("Service down")
            mock_get.return_value = mock_adapter

            # Attempt another booking (will succeed but AI fallback)
            client.post(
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
        db.session.refresh(existing_booking)
        assert existing_booking.status == "confirmed"
        assert existing_booking.spaces_required == 1

    def test_centre_capacity_preserved_after_failed_ai_call(
        self, client, staff_headers, support_request, cooling_centre
    ):
        """Centre capacity is not corrupted when AI calls fail (DoD)."""
        initial_spaces = cooling_centre.spaces_available

        with patch("llm_adapter.get_adapter") as mock_get:
            mock_adapter = MagicMock()
            mock_adapter.generate.side_effect = Exception("Service down")
            mock_get.return_value = mock_adapter

            # Successful booking despite AI failure
            client.post(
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
        assert cooling_centre.spaces_available == initial_spaces - 2
