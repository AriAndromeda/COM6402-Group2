from unittest.mock import Mock

import pytest
import requests
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse

from dashboard.views import API_BASE


pytestmark = pytest.mark.django_db


@pytest.fixture
def browser():
    return Client()


@pytest.fixture
def staff_browser(browser, django_user_model):
    staff = django_user_model.objects.create_user(username="dashboard_staff")
    staff.groups.add(Group.objects.create(name="Heat Shield Staff"))
    browser.force_login(staff)
    return browser


@pytest.fixture
def flask_get(monkeypatch):
    get = Mock(return_value=Mock(status_code=200, **{"json.return_value": []}))
    monkeypatch.setattr("dashboard.views.requests.get", get)
    return get


def test_anonymous_dashboard_request_redirects_to_staff_login(browser, flask_get):
    url = reverse("dashboard:index")
    response = browser.get(url)
    assert response.url == f"{reverse('dashboard:login')}?next={url}"
    flask_get.assert_not_called()


@pytest.mark.parametrize("is_staff", [False, True])
def test_users_outside_dashboard_group_cannot_fetch_metrics(browser, django_user_model, flask_get, is_staff):
    user = django_user_model.objects.create_user(username="outside_group", is_staff=is_staff)
    browser.force_login(user)

    assert browser.get(reverse("dashboard:index")).status_code == 403
    flask_get.assert_not_called()


def test_staff_dashboard_exposes_configured_auto_refresh(staff_browser, flask_get, settings):
    settings.DASHBOARD_REFRESH_SECONDS = "45"
    response = staff_browser.get(reverse("dashboard:index"))

    assert response.status_code == 200
    assert b'data-refresh-seconds="45"' in response.content
    assert b'data-refresh-ready="true"' in response.content
    assert b"dashboard/refresh.js" in response.content
    assert b"Pause auto-refresh" in response.content
    assert "no-store" in response.headers["Cache-Control"]
    assert flask_get.call_count == 3


@pytest.mark.parametrize("invalid", ["invalid", "0", -5, 3601, 10.5, None, True])
def test_invalid_refresh_interval_falls_back_safely(staff_browser, flask_get, settings, invalid):
    settings.DASHBOARD_REFRESH_SECONDS = invalid

    response = staff_browser.get(reverse("dashboard:index"))

    assert b'data-refresh-seconds="30"' in response.content


def test_repeat_get_refreshes_metrics_with_the_same_filters(staff_browser, flask_get):
    first = {"id": 1, "description": "Cooling support", "status": "new", "priority": "high", "area": "Bolton"}
    second = {**first, "id": 2, "description": "Cooling advice"}
    other = {**first, "id": 3, "description": "Other request"}
    centre = {"name": "Town Hall", "capacity": 20, "spaces_available": 10}

    def api_response(payload):
        return Mock(status_code=200, **{"json.return_value": payload})

    flask_get.side_effect = [
        api_response([first, other]), api_response([first, other]), api_response([centre]),
        api_response({"mode": "mock", "availability": "not_configured"}),
        api_response([first, second, other]), api_response([first, second, other]),
        api_response([{**centre, "spaces_available": 5}]),
        api_response({"mode": "live", "availability": "available"}),
    ]
    filters = {"status": "new", "priority": "high", "area": "Bolton", "q": "cooling"}
    url = reverse("dashboard:index")

    initial = staff_browser.get(url, filters)
    refreshed = staff_browser.get(url, filters)

    assert initial.context["total_requests"] == 2
    assert refreshed.context["total_requests"] == 3
    assert refreshed.context["total_available"] == 5
    assert [row["id"] for row in refreshed.context["requests_data"]] == [1, 2]
    assert b"Cooling advice" in refreshed.content
    assert b"Other request" not in refreshed.content
    assert b'value="cooling"' in refreshed.content
    assert b'value="Bolton"' in refreshed.content
    assert b'value="high" selected' in refreshed.content
    assert b'value="new" selected' in refreshed.content
    assert b"AI assistance is not configured for live use" in initial.content
    assert b'id="dashboard-ai-status" class="ai-status-notice" role="alert" hidden' in refreshed.content
    assert [args[0] for args, _ in flask_get.call_args_list] == [
        f"{API_BASE}/requests", f"{API_BASE}/requests?status=new&priority=high&area=Bolton",
        f"{API_BASE}/centres", f"{API_BASE}/llm/status",
    filtered_queue = (
        f"{API_BASE}/requests?status=new&priority=high&area=Bolton&q=cooling"
    )
    assert [args[0] for args, _ in flask_get.call_args_list] == [
        f"{API_BASE}/requests", filtered_queue, f"{API_BASE}/centres",
    ] * 2


def test_unavailable_api_data_is_flagged_for_refresh(staff_browser, flask_get):
    flask_get.side_effect = [Mock(status_code=503), requests.Timeout(), Mock(status_code=503)]

    response = staff_browser.get(reverse("dashboard:index"))

    assert response.status_code == 200
    assert b'data-refresh-ready="false"' in response.content
    assert b"Some dashboard data is unavailable" in response.content
    assert b"Last updated" not in response.content
    assert b"AI status cannot be checked" in response.content


def test_dashboard_notifies_staff_after_live_ai_failure(staff_browser, flask_get):
    def api_response(payload):
        return Mock(status_code=200, **{"json.return_value": payload})

    flask_get.side_effect = [
        api_response([]),
        api_response([]),
        api_response({"mode": "live", "availability": "unavailable"}),
    ]

    response = staff_browser.get(reverse("dashboard:index"))

    assert response.status_code == 200
    assert b"The most recent live AI request failed" in response.content
    assert b"Staff bookings continue manually" in response.content


def test_failed_filtered_queue_is_not_reported_as_a_successful_refresh(staff_browser, flask_get):
    successful = flask_get.return_value
    flask_get.side_effect = [successful, Mock(status_code=503), successful, successful]

    response = staff_browser.get(reverse("dashboard:index"), {"status": "new"})

    assert b'data-refresh-ready="false"' in response.content
    assert b'value="new" selected' in response.content


def test_dashboard_refresh_is_read_only(staff_browser, flask_get):
    assert staff_browser.post(reverse("dashboard:index"), {"status": "completed"}).status_code == 405
    flask_get.assert_not_called()
