from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse

from app import CoolingCentre, SupportRequest, db


pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_browser(django_user_model):
    user = django_user_model.objects.create_user(username="us12_operator")
    user.groups.add(Group.objects.create(name="Heat Shield Staff"))
    browser = Client()
    browser.force_login(user)
    return browser


@pytest.fixture
def flask_dashboard_api(client, monkeypatch):
    def get(url, *, timeout):
        target = urlsplit(url)
        response = client.get(target.path, query_string=target.query)
        return Mock(status_code=response.status_code, **{"json.return_value": response.get_json()})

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


def test_empty_sections_and_waiting_time_fallback(staff_browser, flask_dashboard_api):
    response = staff_browser.get(reverse("dashboard:index"))

    assert b' data-refresh-ready="true"' in response.content
    assert b"No support requests found." in response.content
    assert b"No centres found." in response.content
    assert b"Estimated waiting time for pending requests" in response.content
    assert b"Not available." in response.content
    assert b"does not record when service starts" in response.content


@pytest.mark.parametrize("payload", [
    {"unexpected": "object"},
    [None],
    [{"id": "invalid", "area": "Bolton", "category": "cooling", "status": "new"}],
    [{"id": 1, "area": None, "category": "cooling", "status": "new"}],
    [{"id": 1, "area": "Bolton", "category": "", "status": "new"}],
    [{"id": 1, "area": "Bolton", "category": "cooling", "status": "unknown"}],
])
def test_invalid_request_data_does_not_render_misleading_counts(staff_browser, monkeypatch, payload):
    monkeypatch.setattr("dashboard.views._get_json", lambda path: payload if path == "/requests" else [])

    response = staff_browser.get(reverse("dashboard:index"))

    assert response.status_code == 200
    assert b'data-refresh-ready="false"' in response.content
    assert b"Support demand data is unavailable." in response.content
    assert b"No support requests found." not in response.content


@pytest.mark.parametrize("capacity, available", [(10, 11), (10, -1), (0, 0), ("10", 2), (10, True)])
def test_invalid_capacity_data_does_not_render_occupancy(staff_browser, monkeypatch, capacity, available):
    centres = [{"capacity": capacity, "spaces_available": available, "status": "open"}]
    monkeypatch.setattr("dashboard.views._get_json", lambda path: centres if path == "/centres" else [])

    response = staff_browser.get(reverse("dashboard:index"))

    assert response.status_code == 200
    assert b'data-refresh-ready="false"' in response.content
    assert b"Centre occupancy data is unavailable." in response.content
    assert b'role="meter"' not in response.content


def test_api_failure_distinguishes_unavailable_data_from_empty_results(staff_browser, monkeypatch):
    def get(url, *, timeout):
        raise requests.Timeout()

    monkeypatch.setattr("dashboard.views.requests.get", get)
    response = staff_browser.get(reverse("dashboard:index"))

    assert response.status_code == 200
    assert b'data-refresh-ready="false"' in response.content
    assert b"Support demand data is unavailable." in response.content
    assert b"Centre occupancy data is unavailable." in response.content


@pytest.mark.parametrize("authenticated", [False, True])
def test_resource_visibility_requires_dashboard_staff_access(django_user_model, monkeypatch, authenticated):
    def unexpected_fetch(path):
        pytest.fail("The dashboard fetched data for an unauthorised user")

    monkeypatch.setattr("dashboard.views._get_json", unexpected_fetch)
    browser = Client()
    if authenticated:
        browser.force_login(django_user_model.objects.create_user(username="unauthorised", is_staff=True))

    response = browser.get(reverse("dashboard:index"))

    assert response.status_code == (403 if authenticated else 302)
    assert b'id="dashboard-demand"' not in response.content
