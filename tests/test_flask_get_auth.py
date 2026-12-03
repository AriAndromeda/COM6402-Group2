"""Staff auth required on Flask read endpoints (GDPR / production)."""


PROTECTED_GETS = (
    "/api/requests",
    "/api/requests/1",
    "/api/centres",
    "/api/centres/1",
    "/api/bookings/1",
)


def test_unauthenticated_reads_return_401(client):
    for path in PROTECTED_GETS:
        assert client.get(path).status_code == 401, path


def test_staff_can_list_and_get_requests(client, staff_headers):
    created = client.post(
        "/api/requests",
        json={
            "description": "Auth-gated read case",
            "category": "cooling",
            "area": "Bolton",
        },
    )
    assert created.status_code == 201
    request_id = created.get_json()["id"]

    listed = client.get("/api/requests", headers=staff_headers)
    assert listed.status_code == 200
    assert any(row["id"] == request_id for row in listed.get_json())

    single = client.get(f"/api/requests/{request_id}", headers=staff_headers)
    assert single.status_code == 200
    assert single.get_json()["id"] == request_id


def test_staff_can_read_centres_and_bookings(client, staff_headers):
    centre = client.post(
        "/api/centres",
        headers=staff_headers,
        json={
            "name": "Auth Centre",
            "area": "Bolton",
            "capacity": 10,
            "spaces_available": 10,
            "opening_hours": "09:00-17:00",
            "status": "open",
        },
    )
    assert centre.status_code == 201
    centre_id = centre.get_json()["id"]

    support = client.post(
        "/api/requests",
        json={
            "description": "Booking auth case",
            "category": "cooling",
            "area": "Bolton",
        },
    ).get_json()

    booking = client.post(
        "/api/bookings",
        headers=staff_headers,
        json={
            "request_id": support["id"],
            "centre_id": centre_id,
            "booking_date": "2026-12-04",
            "booking_time": "14:00",
            "spaces_required": 1,
        },
    )
    assert booking.status_code == 201
    booking_id = booking.get_json()["id"]

    assert client.get("/api/centres", headers=staff_headers).status_code == 200
    assert (
        client.get(f"/api/centres/{centre_id}", headers=staff_headers).status_code
        == 200
    )
    assert (
        client.get(f"/api/bookings/{booking_id}", headers=staff_headers).status_code
        == 200
    )


def test_health_and_public_create_remain_open(client):
    assert client.get("/api/health").status_code == 200
    created = client.post(
        "/api/requests",
        json={
            "description": "Public create still allowed",
            "category": "cooling",
            "area": "Bolton",
        },
    )
    assert created.status_code == 201
