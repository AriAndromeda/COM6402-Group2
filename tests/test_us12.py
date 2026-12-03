from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse

from app import CoolingCentre, SupportRequest, db
from dashboard.views import _wait_minutes


pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_browser(django_user_model):
    user = django_user_model.objects.create_user(username="us12_operator")
    user.groups.add(Group.objects.create(name="Heat Shield Staff"))
    browser = Client()
    browser.force_login(user)
    return browser


@pytest.fixture
def flask_dashboard_api(client, staff_headers, monkeypatch):
    """Bridge Django dashboard GETs to Flask with the shared staff token."""
    token = staff_headers["Authorization"].split(" ", 1)[1]
    monkeypatch.setattr(
        "dashboard.views.get_staff_api_token",
        lambda user: token,
    )

    def get(url, *, params=None, headers=None, timeout=None):
        target = urlsplit(url)
        response = client.get(
            target.path,
            query_string=params or target.query,
            headers=headers or {},
        )
        return Mock(
            status_code=response.status_code,
            **{"json.return_value": response.get_json()},
        )

    monkeypatch.setattr("dashboard.views.requests.get", get)


def test_demand_groups_full_queue_and_updates_after_database_changes(
    staff_browser, flask_dashboard_api, client, staff_headers
):
    records = [
        SupportRequest(description="Check in", area="Bolton & Bury", category="welfare", status="new"),
        SupportRequest(description="Call back", area="bolton & bury", category="welfare", status="in progress"),
        SupportRequest(description="Water", area="BOLTON & BURY", category="welfare", status="completed"),
        SupportRequest(description="Find a centre", area="Bolton & Bury", category="cooling", status="new"),
        SupportRequest(description="Check in", area="Oldham", category="welfare", status="completed"),
    ]
    db.session.add_all(records)
    db.session.commit()
    url = reverse("dashboard:index")

    response = staff_browser.get(url, {"status": "new"})

    assert response.status_code == 200
    assert len(response.context["requests_data"]) == 2
    assert response.context["demand"] == [
        {"area": "Bolton & Bury", "category": "cooling", "total": 1, "outstanding": 1},
        {"area": "Bolton & Bury", "category": "welfare", "total": 3, "outstanding": 2},
        {"area": "Oldham", "category": "welfare", "total": 1, "outstanding": 0},
    ]
    assert b'id="dashboard-demand"' in response.content
    assert b'<td data-label="Area">Bolton &amp; Bury</td>' in response.content
    assert b'<td data-label="Total requests">3</td>' in response.content
    assert b'<td data-label="Outstanding requests">2</td>' in response.content

    request_url = f"/api/requests/{records[0].id}"
    assert client.patch(request_url, json={"status": "completed"}).status_code == 401
    assert client.patch(
        request_url, json={"status": "completed"}, headers=staff_headers
    ).status_code == 200
    after_completion = staff_browser.get(url, {"status": "new"})
    assert after_completion.context["demand"][1]["outstanding"] == 1

    db.session.add(SupportRequest(description="New call", area="Bolton & Bury", category="welfare"))
    db.session.commit()

    refreshed = staff_browser.get(url, {"status": "new"})
    assert refreshed.context["demand"][1] == {
        "area": "Bolton & Bury", "category": "welfare", "total": 4, "outstanding": 2,
    }


def test_centres_show_capacity_reservations_and_status(staff_browser, flask_dashboard_api):
    db.session.add_all([
        CoolingCentre(name="Town Hall", area="Bolton", capacity=8, spaces_available=5, status="open"),
        CoolingCentre(name="Library", area="Bury", capacity=12, spaces_available=0, status="open"),
        CoolingCentre(name="Community Centre", area="Oldham", capacity=20, spaces_available=15, status="closed"),
        CoolingCentre(name="Sports Hall", area="Bolton", capacity=5, spaces_available=0, status="closed"),
    ])
    db.session.commit()

    response = staff_browser.get(reverse("dashboard:index"))

    assert response.status_code == 200
    assert [
        (row["status"], row["capacity"], row["occupied"], row["spaces_available"], row["utilisation_pct"])
        for row in response.context["centres"]
    ] == [
        ("open", 8, 3, 5, 37.5),
        ("full", 12, 12, 0, 100.0),
        ("closed", 20, 5, 15, 25.0),
        ("closed", 5, 5, 0, 100.0),
    ]
    assert response.context["total_occupied"] == 25
    assert response.context["overall_utilisation_pct"] == 55.6
    assert b'<td data-label="Occupied">3</td>' in response.content
    assert b">37.5%</span>" in response.content
    assert b">Full</span>" in response.content
    assert response.content.count(b">Closed</span>") == 2


def test_plain_text_api_areas_group_without_decoding_and_render_safely(
    staff_browser, flask_dashboard_api, client, staff_headers
):
    plain_area = "St John's & <North>"
    literal_area = "St John's &amp; <North>"
    description = "St John's & <b>help</b> or literal &amp;"
    for area in (plain_area, f"  {plain_area.upper()}  ", literal_area):
        response = client.post("/api/requests", json={
            "area": area, "description": description, "category": "welfare",
        })
        assert response.status_code == 201
        assert response.json["area"] == area.strip()
        assert response.json["description"] == description

    api_rows = client.get("/api/requests", headers=staff_headers).json
    assert [row["area"] for row in api_rows] == [plain_area, plain_area.upper(), literal_area]
    assert all(row["description"] == description for row in api_rows)

    page = staff_browser.get(reverse("dashboard:index"))
    assert page.status_code == 200
    assert [(row["area"], row["total"], row["outstanding"]) for row in page.context["demand"]] == [
        (plain_area, 2, 2), (literal_area, 1, 1),
    ]
    assert [(row["area"], row["pending"]) for row in page.context["waiting_times"]] == [
        (plain_area, 2), (literal_area, 1),
    ]
    assert b"St John&#x27;s &amp; &lt;North&gt;" in page.content
    assert b"St John&#x27;s &amp;amp; &lt;North&gt;" in page.content
    escaped_description = b"St John&#x27;s &amp; &lt;b&gt;help&lt;/b&gt; or literal &amp;amp;"
    assert escaped_description in page.content
    assert b"<North>" not in page.content
    assert b"<b>help</b>" not in page.content

    detail = staff_browser.get(reverse("dashboard:request_detail", args=[api_rows[0]["id"]]))
    assert detail.status_code == 200
    assert escaped_description in detail.content
    assert b"<b>help</b>" not in detail.content


def test_waiting_times_use_real_history_and_show_only_areas_with_new_requests(
    staff_browser, flask_dashboard_api, client, staff_headers
):
    created = datetime(2025, 7, 1, 10, tzinfo=timezone.utc)

    def add_request(area, status, minutes=None):
        record = SupportRequest(
            description="Sample request", area=area, category="welfare", status=status,
            created_at=created,
            first_started_at=None if minutes is None else created + timedelta(minutes=minutes),
        )
        db.session.add(record)
        return record

    pending = add_request("Bolton", "new")
    add_request(" bolton ", "new")
    add_request("Bury", "new")
    add_request("Salford", "new")
    for index, minutes in enumerate([0, 5, 10, 25, 1000]):
        add_request("BOLTON", "in progress" if index == 0 else "completed", minutes)
    for minutes in [5, 10, 15, 20]:
        add_request("Bury", "completed", minutes)
    for minutes in [1, 2, 3, 4, 5]:
        add_request("Oldham", "in progress", minutes)
    add_request("Bolton", "completed", -1)
    add_request("Bolton", "completed")
    corrupt_created = add_request("Bolton", "completed", 2)
    corrupt_start = add_request("Bolton", "completed", 3)
    db.session.flush()
    db.session.connection().exec_driver_sql(
        "UPDATE support_request SET created_at = ? WHERE id = ?", ("malformed", corrupt_created.id)
    )
    db.session.connection().exec_driver_sql(
        "UPDATE support_request SET first_started_at = ? WHERE id = ?", ("malformed", corrupt_start.id)
    )
    db.session.commit()

    url = reverse("dashboard:index")
    response = staff_browser.get(url, {"area": "Salford", "status": "new"})
    assert b'data-refresh-ready="true"' in response.content
    assert len(response.context["requests_data"]) == 1
    assert response.context["waiting_times"] == [
        {"area": "Bolton", "pending": 2, "sample_size": 5, "minutes": 10},
        {"area": "Bury", "pending": 1, "sample_size": 4, "minutes": None},
        {"area": "Salford", "pending": 1, "sample_size": 0, "minutes": None},
    ]
    assert b'id="dashboard-waiting-times"' in response.content
    assert b'<td data-label="Estimated wait">10 minutes</td>' in response.content
    assert response.content.count(b'<td data-label="Estimated wait">Insufficient data</td>') == 2
    assert b'<td data-label="Historical observations">5</td>' in response.content

    add_request("Bolton", "completed", 12)
    add_request("Bury", "completed", 0)
    db.session.commit()
    status_update = client.patch(
        f"/api/requests/{pending.id}", json={"status": "completed"}, headers=staff_headers
    )
    assert status_update.status_code == 200
    refreshed = staff_browser.get(url, {"area": "Salford", "status": "new"})
    assert refreshed.context["waiting_times"][:2] == [
        {"area": "Bolton", "pending": 1, "sample_size": 6, "minutes": 11},
        {"area": "Bury", "pending": 1, "sample_size": 5, "minutes": 10},
    ]
    assert b'<td data-label="Estimated wait">11 minutes</td>' in refreshed.content


@pytest.mark.parametrize("created, started, expected", [
    ("2025-07-01 10:00:00", "2025-07-01T10:02:30+00:00", 2.5),
    ("2025-07-01T11:00:00+01:00", "2025-07-01T10:00:00+00:00", 0),
    ("2025-07-01T10:00:00Z", "2025-07-01T09:59:00Z", None),
    ("2025-07-01T10:00:00Z", "2025-07-03T10:00:00Z", None),
    ("2025-07-01", "2025-07-01T10:00:00Z", None),
    ("2025-07-01T10:00:00Z", "2025-07-01T11:00:00", None),
    ("invalid", "2025-07-01T10:00:00Z", None),
    ("2025-07-01T10:00:00Z", None, None),
    (None, "2025-07-01T10:00:00Z", None),
])
def test_wait_duration_validates_and_normalises_timestamps(created, started, expected):
    now = datetime(2025, 7, 2, tzinfo=timezone.utc)
    assert _wait_minutes({"created_at": created, "first_started_at": started}, now) == expected


def test_empty_dashboard_sections(staff_browser, flask_dashboard_api):
    response = staff_browser.get(reverse("dashboard:index"))

    assert b' data-refresh-ready="true"' in response.content
    assert b"No support requests found." in response.content
    assert b"No centres found." in response.content
    assert b"Estimated waiting time for pending requests" in response.content
    assert b"No requests are waiting to be processed." in response.content


@pytest.mark.parametrize("payload", [
    {"unexpected": "object"},
    [None],
    [{"id": "invalid", "area": "Bolton", "category": "cooling", "status": "new"}],
    [{"id": 1, "area": None, "category": "cooling", "status": "new"}],
    [{"id": 1, "area": "Bolton", "category": "", "status": "new"}],
    [{"id": 1, "area": "Bolton", "category": "cooling", "status": "unknown"}],
])
def test_invalid_request_data_does_not_render_misleading_counts(staff_browser, monkeypatch, payload):
    monkeypatch.setattr(
        "dashboard.views._get_json",
        lambda path, **_kwargs: payload if path == "/requests" else [],
    )

    response = staff_browser.get(reverse("dashboard:index"))

    assert response.status_code == 200
    assert b'data-refresh-ready="false"' in response.content
    assert b"Support demand data is unavailable." in response.content
    assert b"No support requests found." not in response.content


@pytest.mark.parametrize("capacity, available", [(10, 11), (10, -1), (0, 0), ("10", 2), (10, True)])
def test_invalid_capacity_data_does_not_render_occupancy(staff_browser, monkeypatch, capacity, available):
    centres = [{"capacity": capacity, "spaces_available": available, "status": "open"}]
    monkeypatch.setattr(
        "dashboard.views._get_json",
        lambda path, **_kwargs: centres if path == "/centres" else [],
    )

    response = staff_browser.get(reverse("dashboard:index"))

    assert response.status_code == 200
    assert b'data-refresh-ready="false"' in response.content
    assert b"Centre occupancy data is unavailable." in response.content
    assert b'role="meter"' not in response.content


def test_api_failure_distinguishes_unavailable_data_from_empty_results(staff_browser, monkeypatch):
    def get(url, *, params=None, headers=None, timeout=None):
        raise requests.Timeout()

    monkeypatch.setattr("dashboard.views.requests.get", get)
    response = staff_browser.get(reverse("dashboard:index"))

    assert response.status_code == 200
    assert b'data-refresh-ready="false"' in response.content
    assert b"Support demand data is unavailable." in response.content
    assert b"Centre occupancy data is unavailable." in response.content
    assert b"Waiting-time data is unavailable." in response.content


@pytest.mark.parametrize("authenticated", [False, True])
def test_resource_visibility_requires_dashboard_staff_access(django_user_model, monkeypatch, authenticated):
    def unexpected_fetch(path, **_kwargs):
        pytest.fail("The dashboard fetched data for an unauthorised user")

    monkeypatch.setattr("dashboard.views._get_json", unexpected_fetch)
    browser = Client()
    if authenticated:
        browser.force_login(django_user_model.objects.create_user(username="unauthorised", is_staff=True))

    response = browser.get(reverse("dashboard:index"))

    assert response.status_code == (403 if authenticated else 302)
    assert b'id="dashboard-demand"' not in response.content
    assert b'id="dashboard-waiting-times"' not in response.content
