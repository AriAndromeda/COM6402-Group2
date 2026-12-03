from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse

from app import CoolingCentre, SupportRequest, db, provision_staff


pytestmark = pytest.mark.django_db


def test_staff_queue_is_protected_and_escapes_match_details(django_user_model, monkeypatch):
    browser = Client(enforce_csrf_checks=True)
    url = reverse("dashboard:duplicates")
    fetch = Mock(return_value=Mock(status_code=200, **{"json.return_value": [{
        "id": 7, "decision": "pending", "matched_fields": ["requester_name", "area", "category"],
        "justification": "Same normalised name, area and category.",
        "review_token": "preview",
        "requests": [{"id": 1, "requester_name": "<b>Ada</b>", "description": "<i>Needs help</i>",
                      "status": "new", "priority": "high"}],
    }]}))
    monkeypatch.setattr("dashboard.views.requests.get", fetch)
    assert browser.get(url).status_code == 302
    resident = django_user_model.objects.create_user(username="resident")
    browser.force_login(resident)
    assert browser.get(url).status_code == 403
    fetch.assert_not_called()
    resident.groups.add(Group.objects.create(name="Heat Shield Staff"))
    monkeypatch.setenv("HEATSHIELD_API_TOKEN_RESIDENT", "staff-test-token")
    response = browser.get(url)
    assert response.status_code == 200
    assert b"Same normalised name, area and category." in response.content
    assert b"&lt;b&gt;Ada&lt;/b&gt;" in response.content
    assert b"<i>Needs help</i>" not in response.content
    assert fetch.call_args.kwargs["headers"]["Authorization"] == "Bearer staff-test-token"
    assert browser.post(url, {"flag_id": "7", "decision": "reject", "reason": "Different"}).status_code == 403


def test_staff_forms_review_merge_and_reject_using_flask_api(client, django_user_model, monkeypatch):
    username = "duplicate_operator"
    staff = django_user_model.objects.create_user(username=username)
    staff.groups.add(Group.objects.create(name="Heat Shield Staff"))
    token = provision_staff(username)
    monkeypatch.setenv("HEATSHIELD_API_TOKEN_DUPLICATE_OPERATOR", token)
    for person in ("Ada & <North>", "Ada & <North>", "Clara", "Clara"):
        response = client.post("/api/requests", json={
            "requester_name": person, "area": "Bolton", "category": "cooling",
            "description": "<b>Support</b>",
        })
        assert response.status_code == 201

    def flask_response(method, url, *, headers, timeout, json=None):
        path = url.split("/api/", 1)[1]
        response = client.open(f"/api/{path}", method=method, headers=headers, json=json)
        return Mock(status_code=response.status_code, **{"json.return_value": response.get_json()})

    monkeypatch.setattr("dashboard.views.requests.get", lambda url, **kwargs: flask_response("GET", url, **kwargs))
    monkeypatch.setattr("dashboard.views.requests.post", lambda url, **kwargs: flask_response("POST", url, **kwargs))
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(staff)
    queue_url = reverse("dashboard:duplicates")
    page = browser.get(queue_url)
    assert page.status_code == 200
    assert b"Ada &amp; &lt;North&gt;" in page.content
    assert b"&lt;b&gt;Support&lt;/b&gt;" in page.content
    csrf_token = browser.cookies["csrftoken"].value
    first, second = page.context["flags"]

    merged = browser.post(queue_url, {
        "flag_id": first["id"], "decision": "accept", "review_token": first["review_token"],
        "canonical_id": first["requests"][0]["id"],
    }, HTTP_X_CSRFTOKEN=csrf_token, follow=True)
    assert merged.status_code == 200
    assert len(merged.context["history"]["requests"]) == 2
    assert b"Linked submissions and bookings" in merged.content
    assert b"Request fields before the first merge" in merged.content

    rejected = browser.post(queue_url, {
        "flag_id": second["id"], "decision": "reject", "reason": "Different households",
    }, HTTP_X_CSRFTOKEN=csrf_token, follow=True)
    assert rejected.status_code == 200
    assert b"No potential duplicates are waiting for review." in rejected.content
    resolved = client.get(f"/api/duplicate-flags/{second['id']}", headers={"Authorization": f"Bearer {token}"})
    assert resolved.json["reason"] == "Different households"


def test_us12_dashboard_uses_canonical_demand_and_preserves_centre_capacity(
    client, django_user_model, monkeypatch, staff_headers
):
    now = datetime(2025, 7, 1, tzinfo=timezone.utc)
    for minutes in (5, 10, 20, 30, 60):
        db.session.add(SupportRequest(
            description="Historical request", category="cooling", area="Bolton", status="completed",
            created_at=now, first_started_at=now + timedelta(minutes=minutes),
        ))
    centre = CoolingCentre(name="Hall", area="Bolton", capacity=10, spaces_available=10)
    db.session.add(centre)
    db.session.commit()
    for _ in range(2):
        assert client.post("/api/requests", json={
            "requester_name": "Fictional person", "area": "Bolton", "category": "cooling", "description": "Cooling",
        }).status_code == 201
    flag, = client.get("/api/duplicate-flags", headers=staff_headers).json
    canonical_id = flag["requests"][0]["id"]
    source_id = flag["requests"][1]["id"]
    for request_id in (canonical_id, source_id):
        assert client.post("/api/bookings", headers=staff_headers, json={
            "request_id": request_id, "centre_id": centre.id, "booking_date": "2030-07-01",
            "booking_time": "10:00", "spaces_required": 2,
        }).status_code == 201
    flag, = client.get("/api/duplicate-flags", headers=staff_headers).json

    def api_get(url, *, params=None, headers=None, timeout):
        target = urlsplit(url)
        response = client.get(target.path, query_string=params or target.query, headers=headers)
        return Mock(status_code=response.status_code, **{"json.return_value": response.get_json()})

    monkeypatch.setattr("dashboard.views.requests.get", api_get)
    monkeypatch.setenv("HEATSHIELD_API_TOKEN_METRICS_REVIEWER", staff_headers["Authorization"].split()[1])
    operator = django_user_model.objects.create_user(username="metrics_reviewer")
    operator.groups.add(Group.objects.create(name="Heat Shield Staff"))
    browser = Client()
    browser.force_login(operator)
    index = reverse("dashboard:index")
    before = browser.get(index)
    assert before.context["demand"] == [
        {"area": "Bolton", "category": "cooling", "total": 7, "outstanding": 2},
    ]
    assert before.context["waiting_times"] == [
        {"area": "Bolton", "pending": 2, "sample_size": 5, "minutes": 20},
    ]
    assert before.context["centres"][0]["spaces_available"] == 6

    assert client.post(f"/api/duplicate-flags/{flag['id']}/accept", headers=staff_headers, json={
        "canonical_id": canonical_id, "review_token": flag["review_token"],
    }).status_code == 200
    after = browser.get(index)
    assert after.context["demand"] == [
        {"area": "Bolton", "category": "cooling", "total": 6, "outstanding": 1},
    ]
    assert after.context["waiting_times"] == [
        {"area": "Bolton", "pending": 1, "sample_size": 5, "minutes": 20},
    ]
    assert after.context["centres"][0]["spaces_available"] == 6
    assert after.context["centres"][0]["occupied"] == 4
    assert b'data-refresh-ready="true"' in after.content


@pytest.fixture
def review_browser(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="coverage_reviewer")
    user.groups.add(Group.objects.create(name="Heat Shield Staff"))
    monkeypatch.setenv("HEATSHIELD_API_TOKEN_COVERAGE_REVIEWER", "fixture-staff-token")
    browser = Client()
    browser.force_login(user)
    return browser


def test_duplicate_queue_reports_missing_staff_token(review_browser, monkeypatch):
    monkeypatch.delenv("HEATSHIELD_API_TOKEN_COVERAGE_REVIEWER")
    get = Mock()
    monkeypatch.setattr("dashboard.views.requests.get", get)
    response = review_browser.get(reverse("dashboard:duplicates"))
    assert response.status_code == 503
    assert b"Staff API authorisation is unavailable." in response.content
    assert b"No potential duplicates are waiting" not in response.content
    get.assert_not_called()


@pytest.mark.parametrize(("backend", "http_status", "message"), [
    (401, 403, b"Staff API authorisation was rejected."),
    (403, 403, b"Staff API authorisation was rejected."),
    (500, 503, b"The duplicate review service is unavailable."),
    ("timeout", 503, b"The duplicate review service is unavailable."),
    ("invalid-json", 503, b"The duplicate review service is unavailable."),
    ("unexpected-error-shape", 503, b"The duplicate review service is unavailable."),
])
def test_duplicate_queue_distinguishes_backend_failures_from_empty_queue(
    review_browser, monkeypatch, backend, http_status, message
):
    get = Mock()
    if backend == "timeout":
        get.side_effect = requests.Timeout("fixture timeout")
    elif backend == "invalid-json":
        get.return_value = Mock(status_code=200)
        get.return_value.json.side_effect = ValueError("invalid fixture JSON")
    elif backend == "unexpected-error-shape":
        get.return_value = Mock(status_code=409, **{"json.return_value": {"error": 123}})
    else:
        get.return_value = Mock(status_code=backend)
    monkeypatch.setattr("dashboard.views.requests.get", get)
    response = review_browser.get(reverse("dashboard:duplicates"))
    assert response.status_code == http_status
    assert message in response.content
    assert b"No potential duplicates are waiting" not in response.content
    assert response.context["flags"] == []


@pytest.mark.parametrize("data", [
    {"flag_id": "0", "decision": "reject"},
    {"flag_id": "7", "decision": "unsupported"},
    {"flag_id": "7", "decision": "accept", "canonical_id": ""},
])
def test_invalid_review_submission_does_not_call_write_api(review_browser, monkeypatch, data):
    get = Mock(return_value=Mock(status_code=200, **{"json.return_value": []}))
    post = Mock()
    monkeypatch.setattr("dashboard.views.requests.get", get)
    monkeypatch.setattr("dashboard.views.requests.post", post)
    response = review_browser.post(reverse("dashboard:duplicates"), data)
    assert response.status_code == 400
    assert b"Select a valid duplicate review action and request." in response.content
    post.assert_not_called()
    get.assert_called_once()


@pytest.mark.parametrize("status", [400, 404, 409])
def test_duplicate_review_displays_api_validation_and_conflicts(review_browser, monkeypatch, status):
    message = "Review <b>changed</b>; reload the comparison."
    get = Mock(return_value=Mock(status_code=200, **{"json.return_value": []}))
    post = Mock(return_value=Mock(status_code=status, **{"json.return_value": {"error": message}}))
    monkeypatch.setattr("dashboard.views.requests.get", get)
    monkeypatch.setattr("dashboard.views.requests.post", post)
    response = review_browser.post(reverse("dashboard:duplicates"), {
        "flag_id": "7", "decision": "accept", "canonical_id": "10", "review_token": "fixture-review",
    })
    assert response.status_code == status
    assert b"Review &lt;b&gt;changed&lt;/b&gt;" in response.content
    assert b"<b>changed</b>" not in response.content
    assert post.call_args.args[0].endswith("/duplicate-flags/7/accept")
    assert post.call_args.kwargs["json"] == {"canonical_id": 10, "review_token": "fixture-review"}


@pytest.mark.parametrize("status", [200, 409])
def test_booking_cancel_view_redirects_or_displays_conflict(
    review_browser, monkeypatch, status
):
    history = {"canonical_id": 10, "requests": []}
    get = Mock(return_value=Mock(status_code=200, **{"json.return_value": history}))
    post = Mock(return_value=Mock(status_code=status, **{"json.return_value": {
        "error": "Reservation already released",
    }}))
    monkeypatch.setattr("dashboard.views.requests.get", get)
    monkeypatch.setattr("dashboard.views.requests.post", post)
    url = reverse("dashboard:cancel_duplicate_booking", args=[10, 3])
    assert review_browser.get(url).status_code == 405
    post.assert_not_called()
    response = review_browser.post(url, {"reason": "Redundant reservation"})
    assert post.call_args.args[0].endswith("/requests/10/duplicate-history/bookings/3/cancel")
    assert post.call_args.kwargs["json"] == {"reason": "Redundant reservation"}
    assert post.call_args.kwargs["headers"] == {"Authorization": "Bearer fixture-staff-token"}
    if status == 200:
        assert response.status_code == 302
        assert response.url == reverse("dashboard:duplicate_history", args=[10])
        get.assert_not_called()
    else:
        assert response.status_code == 409
        assert response.context["history"] == history
        assert b"Reservation already released" in response.content


def test_retired_request_detail_points_staff_to_canonical_history(
    review_browser, monkeypatch
):
    get = Mock(return_value=Mock(status_code=200, **{"json.return_value": {
        "id": 7, "status": "new", "description": "Original details",
    }}))
    patch = Mock(return_value=Mock(status_code=409))
    monkeypatch.setattr("dashboard.views.requests.get", get)
    monkeypatch.setattr("dashboard.views.requests.patch", patch)
    response = review_browser.post(reverse("dashboard:request_detail", args=[7]), {"status": "in progress"})
    assert response.status_code == 200
    assert b"This request is no longer active." in response.content
    assert reverse("dashboard:duplicate_history", args=[7]).encode() in response.content
    assert patch.call_args.kwargs["json"] == {"status": "in progress"}

@pytest.mark.parametrize("case", ["malformed_queue", "malformed_history", "malformed_accept"])
def test_malformed_successful_duplicate_api_response_is_a_controlled_error(review_browser, monkeypatch, case):
    get = Mock(return_value=Mock(status_code=200, **{"json.return_value": []}))
    post = Mock(return_value=Mock(status_code=200, **{"json.return_value": {}}))
    monkeypatch.setattr("dashboard.views.requests.get", get)
    monkeypatch.setattr("dashboard.views.requests.post", post)
    review_browser.raise_request_exception = False

    if case == "malformed_queue":
        get.return_value.json.return_value = [{"id": 5, "requests": [None]}]
        response = review_browser.get(reverse("dashboard:duplicates"))
    elif case == "malformed_history":
        get.return_value.json.return_value = {"canonical_id": 7, "requests": [{"id": "not-an-id"}]}
        response = review_browser.get(reverse("dashboard:duplicate_history", args=[7]))
    else:
        response = review_browser.post(reverse("dashboard:duplicates"), {
            "flag_id": "5", "decision": "accept", "canonical_id": "7", "review_token": "fixture-token",
        })
    assert response.status_code == 503
    assert b"The duplicate review service is unavailable." in response.content
