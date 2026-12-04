"""Thorough API tests beyond unit coverage: OpenAPI/Swagger + multi-step flows."""

from pathlib import Path

import yaml

from app.controllers.docs_bp import load_openapi_document

REPO_ROOT = Path(__file__).resolve().parents[1]
OPENAPI_PATH = REPO_ROOT / "openapi.yaml"

_TYPE_CHECKS = {
    "string": lambda value: isinstance(value, str),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "boolean": lambda value: isinstance(value, bool),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
}


def _component_schema(name):
    document = load_openapi_document()
    schema = document["components"]["schemas"][name]
    assert isinstance(schema, dict), f"Missing OpenAPI schema: {name}"
    return schema


def _validate_against_openapi_schema(payload, schema_name):
    """Validate a JSON payload against an OpenAPI component schema."""
    schema = _component_schema(schema_name)
    assert isinstance(payload, dict), f"{schema_name} payload must be an object"

    required = schema.get("required") or []
    missing = [key for key in required if key not in payload]
    assert not missing, f"{schema_name} missing required keys: {missing}"

    properties = schema.get("properties") or {}
    for key, value in payload.items():
        if key not in properties:
            # OpenAPI default is to allow additional properties.
            continue
        prop = properties[key]
        expected_type = prop.get("type")
        if expected_type:
            checker = _TYPE_CHECKS[expected_type]
            assert checker(value), (
                f"{schema_name}.{key} expected {expected_type}, got {type(value).__name__}"
            )
        if "enum" in prop and value is not None:
            assert value in prop["enum"], (
                f"{schema_name}.{key} value {value!r} not in {prop['enum']}"
            )
        if expected_type == "string" and "maxLength" in prop:
            assert len(value) <= prop["maxLength"]
        if expected_type == "integer" and "minimum" in prop and value is not None:
            assert value >= prop["minimum"]


# ---------------------------------------------------------------------------
# OpenAPI / Swagger surface
# ---------------------------------------------------------------------------


def test_openapi_yaml_exists_and_parses():
    assert OPENAPI_PATH.is_file()
    with OPENAPI_PATH.open(encoding="utf-8") as handle:
        document = yaml.safe_load(handle)

    assert document["openapi"].startswith("3.")
    assert document["info"]["title"] == "HeatShield API"
    assert document["servers"][0]["url"] == "/"
    create_schema = document["components"]["schemas"]["SupportRequestCreate"]
    response_schema = document["components"]["schemas"]["SupportRequest"]
    assert "requester_name" in create_schema["properties"]
    assert "requester_name" not in response_schema.get("properties", {})
    assert "captcha_token" in create_schema["properties"]
    assert "captcha_answer" in create_schema["properties"]
    assert "status" not in create_schema["properties"]
    assert "captcha_token" in create_schema["required"]
    assert "captcha_answer" in create_schema["required"]
    assert "CaptchaChallenge" in document["components"]["schemas"]
    paths = document["paths"]
    for required_path in (
        "/api/health",
        "/api/captcha",
        "/api/requests",
        "/api/requests/{request_id}",
        "/api/centres",
        "/api/centres/{centre_id}",
        "/api/bookings",
        "/api/bookings/{booking_id}",
        "/api/docs",
        "/api/openapi.json",
    ):
        assert required_path in paths
    assert "429" in paths["/api/captcha"]["get"]["responses"]
    assert "503" in paths["/api/captcha"]["get"]["responses"]

    # Staff-protected operations document role/auth failures and key conflicts.
    assert "403" in paths["/api/requests"]["get"]["responses"]
    assert "403" in paths["/api/requests/{request_id}"]["patch"]["responses"]
    assert "404" in paths["/api/requests/{request_id}"]["get"]["responses"]
    assert "409" in paths["/api/bookings"]["post"]["responses"]
    assert "409" in paths["/api/requests/{request_id}"]["delete"]["responses"]


def test_load_openapi_document_matches_file():
    loaded = load_openapi_document()
    with OPENAPI_PATH.open(encoding="utf-8") as handle:
        from_file = yaml.safe_load(handle)
    assert loaded == from_file


def test_openapi_json_endpoint(client):
    response = client.get("/api/openapi.json")
    assert response.status_code == 200
    body = response.get_json()
    assert body["openapi"].startswith("3.")
    assert "/api/requests" in body["paths"]
    assert "BearerAuth" in body["components"]["securitySchemes"]


def test_openapi_yaml_endpoint(client):
    response = client.get("/api/openapi.yaml")
    assert response.status_code == 200
    assert "HeatShield API" in response.get_data(as_text=True)
    assert "text/yaml" in response.content_type or "yaml" in response.content_type


def test_swagger_ui_docs_endpoint(client):
    response = client.get("/api/docs/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "swagger" in html.lower()
    assert "/api/openapi.json" in html


# ---------------------------------------------------------------------------
# Contract checks against OpenAPI component schemas
# ---------------------------------------------------------------------------


def test_responses_validate_against_openapi_schemas(client, staff_headers):
    created = client.post(
        "/api/requests",
        json={
            "description": "Contract-check water assistance",
            "category": "welfare",
            "area": "Bolton",
            "priority": "high",
            "requester_name": "Alex Example",
        },
    )
    assert created.status_code == 201
    created_body = created.get_json()
    _validate_against_openapi_schema(created_body, "SupportRequest")
    assert "requester_name" not in created_body

    listed = client.get("/api/requests", headers=staff_headers)
    assert listed.status_code == 200
    assert isinstance(listed.get_json(), list)
    _validate_against_openapi_schema(listed.get_json()[0], "SupportRequest")
    assert "requester_name" not in listed.get_json()[0]

    centre = client.post(
        "/api/centres",
        headers=staff_headers,
        json={
            "name": "Contract Centre",
            "area": "Bolton",
            "capacity": 12,
            "opening_hours": "09:00-17:00",
        },
    )
    assert centre.status_code == 201
    centre_body = centre.get_json()
    _validate_against_openapi_schema(centre_body, "CoolingCentre")

    booking = client.post(
        "/api/bookings",
        headers=staff_headers,
        json={
            "request_id": created_body["id"],
            "centre_id": centre_body["id"],
            "booking_date": "2026-12-04",
            "booking_time": "14:00",
            "spaces_required": 2,
        },
    )
    assert booking.status_code == 201
    _validate_against_openapi_schema(booking.get_json(), "Booking")

    health = client.get("/api/health")
    assert health.status_code == 200
    _validate_against_openapi_schema(health.get_json(), "HealthStatus")


# ---------------------------------------------------------------------------
# End-to-end operational flow (beyond single-endpoint unit tests)
# ---------------------------------------------------------------------------


def test_end_to_end_request_centre_booking_lifecycle(client, staff_headers):
    """Public create → staff filter/search → centre → booking → update → delete."""
    create = client.post(
        "/api/requests",
        json={
            "description": "Elderly resident needs cooling support in Bolton",
            "category": "cooling",
            "area": "Bolton",
            "priority": "medium",
        },
    )
    assert create.status_code == 201
    request_id = create.get_json()["id"]

    by_area = client.get("/api/requests?area=bolton", headers=staff_headers)
    assert by_area.status_code == 200
    assert any(row["id"] == request_id for row in by_area.get_json())

    by_text = client.get(
        "/api/requests?q=cooling%20support",
        headers=staff_headers,
    )
    assert by_text.status_code == 200
    assert any(row["id"] == request_id for row in by_text.get_json())

    by_id_search = client.get(
        f"/api/requests?q={request_id}",
        headers=staff_headers,
    )
    assert by_id_search.status_code == 200
    assert [row["id"] for row in by_id_search.get_json()] == [request_id]

    detail = client.get(f"/api/requests/{request_id}", headers=staff_headers)
    assert detail.status_code == 200
    assert detail.get_json()["status"] == "new"

    patched = client.patch(
        f"/api/requests/{request_id}",
        headers=staff_headers,
        json={"status": "in progress", "priority": "high"},
    )
    assert patched.status_code == 200
    assert patched.get_json()["status"] == "in progress"
    assert patched.get_json()["priority"] == "high"

    centre = client.post(
        "/api/centres",
        headers=staff_headers,
        json={
            "name": "Bolton Library Cooling Centre",
            "area": "Bolton",
            "capacity": 20,
            "opening_hours": "09:00-17:00",
            "status": "open",
        },
    )
    assert centre.status_code == 201
    centre_id = centre.get_json()["id"]
    assert centre.get_json()["spaces_available"] == 20

    centres = client.get("/api/centres", headers=staff_headers)
    assert centres.status_code == 200
    assert any(row["id"] == centre_id for row in centres.get_json())

    booking = client.post(
        "/api/bookings",
        headers=staff_headers,
        json={
            "request_id": request_id,
            "centre_id": centre_id,
            "booking_date": "2026-12-04",
            "booking_time": "15:00",
            "spaces_required": 3,
        },
    )
    assert booking.status_code == 201
    booking_id = booking.get_json()["id"]
    assert booking.get_json()["status"] == "confirmed"

    centre_after = client.get(
        f"/api/centres/{centre_id}",
        headers=staff_headers,
    )
    assert centre_after.status_code == 200
    assert centre_after.get_json()["spaces_available"] == 17

    fetched_booking = client.get(
        f"/api/bookings/{booking_id}",
        headers=staff_headers,
    )
    assert fetched_booking.status_code == 200
    assert fetched_booking.get_json()["request_id"] == request_id

    conflict = client.post(
        "/api/bookings",
        headers=staff_headers,
        json={
            "request_id": request_id,
            "centre_id": centre_id,
            "booking_date": "2026-12-04",
            "booking_time": "16:00",
            "spaces_required": 100,
        },
    )
    assert conflict.status_code == 409
    assert "error" in conflict.get_json()

    deleted = client.delete(
        f"/api/requests/{request_id}",
        headers=staff_headers,
    )
    assert deleted.status_code == 204

    missing = client.get(f"/api/requests/{request_id}", headers=staff_headers)
    assert missing.status_code == 404
    assert "error" in missing.get_json()


def test_protected_endpoints_require_staff_auth(client):
    """Smoke matrix: protected reads/writes reject anonymous callers."""
    protected = [
        ("GET", "/api/requests"),
        ("GET", "/api/requests/1"),
        ("PATCH", "/api/requests/1"),
        ("DELETE", "/api/requests/1"),
        ("GET", "/api/centres"),
        ("POST", "/api/centres"),
        ("GET", "/api/centres/1"),
        ("POST", "/api/bookings"),
        ("GET", "/api/bookings/1"),
    ]
    for method, path in protected:
        response = client.open(path, method=method, json={})
        assert response.status_code == 401, f"{method} {path} expected 401"


def test_public_create_still_works_without_auth(client):
    response = client.post(
        "/api/requests",
        json={
            "description": "Anonymous public submission still allowed",
            "category": "welfare",
            "area": "Horwich",
        },
    )
    assert response.status_code == 201
    body = response.get_json()
    assert body["priority"] == "medium"
    assert body["status"] == "new"


def test_validation_errors_are_consistent_json(client, staff_headers):
    missing = client.post(
        "/api/requests",
        json={"category": "welfare", "area": "Bolton"},
    )
    assert missing.status_code == 400
    assert isinstance(missing.get_json().get("error"), str)

    bad_enum = client.post(
        "/api/requests",
        json={
            "description": "Bad category value",
            "category": "not-a-real-category",
            "area": "Bolton",
        },
    )
    assert bad_enum.status_code == 400
    assert "error" in bad_enum.get_json()

    bad_centre = client.post(
        "/api/centres",
        headers=staff_headers,
        json={"name": "No capacity centre", "area": "Bolton"},
    )
    assert bad_centre.status_code == 400
    assert "error" in bad_centre.get_json()
