
"""US05 – Search, Filtering and API Testing.

Tests cover individual filters, combined queries, unmatched searches,
invalid filter values and the API health-check endpoint.

Framework: pytest
Run: python -m pytest tests/test_us05.py -v
"""

import pytest


def _create_request(client, staff_headers=None, **fields):
    """Create a request; apply status via staff PATCH when provided."""
    status = fields.pop("status", None)
    response = client.post("/api/requests", json=fields)
    assert response.status_code == 201, response.get_json()
    if status is not None and status != "new":
        assert staff_headers is not None
        patched = client.patch(
            f"/api/requests/{response.json['id']}",
            headers=staff_headers,
            json={"status": status},
        )
        assert patched.status_code == 200, patched.get_json()
    return response


def test_filter_by_category(client, staff_headers):
    """Verify that requests can be filtered by category."""
    response = client.post("/api/requests", json={
        "description": "Water assistance needed",
        "category": "welfare",
        "area": "Bolton"
    })
    assert response.status_code == 201

    response = client.post("/api/requests", json={
        "description": "Cooling centre required",
        "category": "cooling",
        "area": "Manchester"
    })
    assert response.status_code == 201

    # Retrieve only welfare requests
    response = client.get("/api/requests?category=welfare", headers=staff_headers)

    assert response.status_code == 200
    assert len(response.json) == 1
    assert response.json[0]["category"] == "welfare"
    assert response.json[0]["description"] == "Water assistance needed"


def test_filter_by_status(client, staff_headers):
    """Verify that requests can be filtered by status."""
    _create_request(
        client,
        staff_headers,
        description="Water assistance needed",
        category="welfare",
        area="Bolton",
        status="new",
    )
    _create_request(
        client,
        staff_headers,
        description="Cooling assistance required",
        category="cooling",
        area="Manchester",
        status="in progress",
    )

    # Retrieve only requests that are in progress
    response = client.get("/api/requests?status=in%20progress", headers=staff_headers)

    assert response.status_code == 200
    assert len(response.json) == 1
    assert response.json[0]["status"] == "in progress"
    assert response.json[0]["description"] == "Cooling assistance required"


def test_filter_by_priority(client, staff_headers):
    """Verify that requests can be filtered by priority."""
    response = client.post("/api/requests", json={
        "description": "Urgent water assistance",
        "category": "welfare",
        "area": "Bolton",
        "priority": "high"
    })
    assert response.status_code == 201

    response = client.post("/api/requests", json={
        "description": "General cooling advice",
        "category": "cooling",
        "area": "Manchester",
        "priority": "low"
    })
    assert response.status_code == 201

    # Retrieve only high-priority requests
    response = client.get("/api/requests?priority=high", headers=staff_headers)

    assert response.status_code == 200
    assert len(response.json) == 1
    assert response.json[0]["priority"] == "high"
    assert response.json[0]["description"] == "Urgent water assistance"


def test_filter_by_area(client, staff_headers):
    """Verify case-insensitive filtering by geographical area."""
    response = client.post("/api/requests", json={
        "description": "Water assistance needed",
        "category": "welfare",
        "area": "Bolton"
    })
    assert response.status_code == 201

    response = client.post("/api/requests", json={
        "description": "Cooling assistance needed",
        "category": "cooling",
        "area": "Manchester"
    })
    assert response.status_code == 201

    # Lowercase search should match the stored value "Bolton"
    response = client.get("/api/requests?area=bolton", headers=staff_headers)

    assert response.status_code == 200
    assert len(response.json) == 1
    assert response.json[0]["area"] == "Bolton"
    assert response.json[0]["description"] == "Water assistance needed"


def test_combined_filters(client, staff_headers):
    """Verify that all four filters work together."""
    requests = [
        {
            "description": "Urgent water assistance",
            "category": "welfare",
            "area": "Bolton",
            "priority": "high",
            "status": "new"
        },
        {
            "description": "General welfare assistance",
            "category": "welfare",
            "area": "Bolton",
            "priority": "low",
            "status": "new"
        },
        {
            "description": "Urgent cooling assistance",
            "category": "cooling",
            "area": "Manchester",
            "priority": "high",
            "status": "new"
        }
    ]

    for data in requests:
        _create_request(client, staff_headers, **data)

    # Apply category, area, priority and status filters
    response = client.get(
        "/api/requests",
        query_string={
            "category": "welfare",
            "area": "bolton",
            "priority": "high",
            "status": "new",
        },
        headers=staff_headers,
    )

    assert response.status_code == 200
    assert len(response.json) == 1
    assert response.json[0]["description"] == "Urgent water assistance"


def test_health_check(client):
    """Verify that the API health-check endpoint responds correctly."""
    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json == {"status": "ok"}


@pytest.mark.parametrize(
    "filters",
    [
        {"category": "medical"},
        {"status": "completed"},
        {"priority": "critical"},
        {"area": "Liverpool"},
        {
            "category": "welfare",
            "priority": "high",
            "area": "Manchester"
        }
    ]
)
def test_filters_with_no_matching_results(client, staff_headers, filters):
    """Verify that searches without matches return an empty list."""
    _create_request(
        client,
        staff_headers,
        description="Water assistance needed",
        category="welfare",
        area="Bolton",
        priority="low",
        status="new",
    )

    response = client.get(
        "/api/requests",
        query_string=filters,
        headers=staff_headers,
    )

    assert response.status_code == 200
    assert response.json == []


@pytest.mark.parametrize(
    "filters, expected_descriptions",
    [
        (
            {"category": "welfare", "area": "Bolton"},
            ["Urgent water support", "General welfare support"]
        ),
        (
            {
                "category": "welfare",
                "area": "Bolton",
                "priority": "high"
            },
            ["Urgent water support"]
        ),
        (
            {
                "category": "welfare",
                "area": "bolton",
                "priority": "high",
                "status": "new"
            },
            ["Urgent water support"]
        )
    ]
)
def test_multiple_filter_combinations(
    client, staff_headers, filters, expected_descriptions
):
    """Verify two-, three- and four-parameter filter combinations."""
    requests = [
        {
            "description": "Urgent water support",
            "category": "welfare",
            "area": "Bolton",
            "priority": "high",
            "status": "new"
        },
        {
            "description": "General welfare support",
            "category": "welfare",
            "area": "Bolton",
            "priority": "low",
            "status": "new"
        },
        {
            "description": "Urgent cooling support",
            "category": "cooling",
            "area": "Manchester",
            "priority": "high",
            "status": "in progress"
        }
    ]

    for data in requests:
        _create_request(client, staff_headers, **data)

    response = client.get(
        "/api/requests",
        query_string=filters,
        headers=staff_headers,
    )

    assert response.status_code == 200

    # Compare the complete set of matching descriptions
    actual_descriptions = [
        item["description"] for item in response.json
    ]

    assert sorted(actual_descriptions) == sorted(
        expected_descriptions
    )


@pytest.mark.parametrize(
    "filters",
    [
        {"category": "invalid-category"},
        {"status": "unknown"},
        {"priority": "urgent"},
        {"area": "NonexistentArea"}
    ]
)
def test_invalid_filter_values(client, staff_headers, filters):
    """Verify existing behaviour for unsupported filter values."""
    _create_request(
        client,
        staff_headers,
        description="Water assistance needed",
        category="welfare",
        area="Bolton",
        priority="high",
        status="new",
    )

    response = client.get(
        "/api/requests",
        query_string=filters,
        headers=staff_headers,
    )

    # The current API returns an empty list, not HTTP 400
    assert response.status_code == 200
    assert response.json == []


def test_free_text_q_filters_description_case_insensitive(
    client, staff_headers
):
    """GET /api/requests?q= matches description substrings server-side."""
    for payload in (
        {
            "description": "Urgent water assistance",
            "category": "welfare",
            "area": "Bolton",
        },
        {
            "description": "Cooling centre place needed",
            "category": "cooling",
            "area": "Manchester",
        },
    ):
        assert client.post("/api/requests", json=payload).status_code == 201

    response = client.get(
        "/api/requests",
        query_string={"q": "WATER"},
        headers=staff_headers,
    )
    assert response.status_code == 200
    assert len(response.json) == 1
    assert response.json[0]["description"] == "Urgent water assistance"


def test_free_text_q_matches_punctuation_and_request_id(
    client, staff_headers
):
    """Punctuation in descriptions is searchable; exact id also matches."""
    created = client.post(
        "/api/requests",
        json={
            "description": "Resident needs water & shade near St Mary's",
            "category": "welfare",
            "area": "Bolton",
        },
    )
    assert created.status_code == 201
    request_id = created.get_json()["id"]

    by_punct = client.get(
        "/api/requests",
        query_string={"q": "St Mary's"},
        headers=staff_headers,
    )
    assert by_punct.status_code == 200
    assert len(by_punct.json) == 1
    assert "&" in by_punct.json[0]["description"]

    by_id = client.get(
        "/api/requests",
        query_string={"q": str(request_id)},
        headers=staff_headers,
    )
    assert by_id.status_code == 200
    assert len(by_id.json) == 1
    assert by_id.json[0]["id"] == request_id


def test_free_text_q_combines_with_other_filters(client, staff_headers):
    """Free-text q is ANDed with existing enum/area filters."""
    for payload in (
        {
            "description": "Urgent water assistance",
            "category": "welfare",
            "area": "Bolton",
            "priority": "high",
            "status": "new",
        },
        {
            "description": "Urgent water assistance",
            "category": "welfare",
            "area": "Manchester",
            "priority": "high",
            "status": "new",
        },
        {
            "description": "General welfare check",
            "category": "welfare",
            "area": "Bolton",
            "priority": "low",
            "status": "new",
        },
    ):
        _create_request(client, staff_headers, **payload)

    response = client.get(
        "/api/requests",
        query_string={"area": "bolton", "q": "water", "priority": "high"},
        headers=staff_headers,
    )
    assert response.status_code == 200
    assert len(response.json) == 1
    assert response.json[0]["area"] == "Bolton"
    assert "water" in response.json[0]["description"].lower()


def test_free_text_q_empty_or_whitespace_ignored(client, staff_headers):
    """Blank q does not narrow the result set."""
    assert client.post(
        "/api/requests",
        json={
            "description": "Water assistance needed",
            "category": "welfare",
            "area": "Bolton",
        },
    ).status_code == 201

    response = client.get(
        "/api/requests",
        query_string={"q": "   "},
        headers=staff_headers,
    )
    assert response.status_code == 200
    assert len(response.json) == 1
