from unittest.mock import Mock

import pytest
import requests
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse

from app import SupportRequest, db, provision_staff


pytestmark = pytest.mark.django_db


def test_review_page_requires_staff_and_escapes_original_recommendation(django_user_model, monkeypatch):
    review = reverse("dashboard:triage_review", args=[7])
    browser = Client(enforce_csrf_checks=True)
    member = django_user_model.objects.create_user(username="triage_reviewer")
    api = Mock(return_value=_listing([{
        "id": 8, "status": "pending_review", "origin": "ai", "revision": 0,
        "summary": "Staff working text",
        "original_recommendation": {"source": "simulation", "summary": "<b>AI draft</b>"},
    }]))
    monkeypatch.setattr("dashboard.views.requests.request", api)
    assert browser.get(review).status_code == 302
    browser.force_login(member)
    assert browser.get(review).status_code == 403
    api.assert_not_called()
    member.groups.add(Group.objects.create(name="Heat Shield Staff"))
    monkeypatch.setenv("HEATSHIELD_API_TOKEN_TRIAGE_REVIEWER", "fixture-token")
    response = browser.get(review)
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    assert b"&lt;b&gt;AI draft&lt;/b&gt;" in response.content
    assert b"Simulated recommendation" in response.content
    assert browser.post(review, {"action": "generate"}).status_code == 403


@pytest.fixture
def staff_browser(django_user_model, monkeypatch):
    member = django_user_model.objects.create_user(username="triage_tester")
    member.groups.add(Group.objects.create(name="Heat Shield Staff"))
    monkeypatch.setenv("HEATSHIELD_API_TOKEN_TRIAGE_TESTER", "fixture-token")
    browser = Client()
    browser.force_login(member)
    return browser


def _response(status, payload=None):
    return Mock(status_code=status, **{"json.return_value": payload})


def _listing(drafts):
    return _response(200, {"drafts": drafts})


@pytest.mark.parametrize(("backend", "status", "message"), [
    (401, 403, b"Staff API authorisation was rejected."),
    (403, 403, b"Staff API authorisation was rejected."),
    (404, 404, b"could not be found"),
    (500, 500, b"triage service is unavailable"),
    ("timeout", 503, b"triage service is unavailable"),
    ("wrong_shape", 503, b"unavailable draft list"),
    ("no_token", 503, b"Staff API authorisation is unavailable."),
])
def test_review_reports_failed_reads_without_showing_service_details(staff_browser, monkeypatch, backend, status, message):
    api = Mock()
    if backend == "no_token":
        monkeypatch.delenv("HEATSHIELD_API_TOKEN_TRIAGE_TESTER")
    elif backend == "timeout":
        api.side_effect = requests.Timeout("private exception text")
    elif backend == "wrong_shape":
        api.return_value = _response(200, {"unexpected": "shape"})
    else:
        api.return_value = _response(backend)
    monkeypatch.setattr("dashboard.views.requests.request", api)
    page = staff_browser.get(reverse("dashboard:triage_review", args=[7]))
    assert page.status_code == status
    assert message in page.content
    assert b"private exception text" not in page.content
    if backend == "no_token":
        api.assert_not_called()


@pytest.mark.parametrize(("action", "method", "suffix"), [
    ("generate", "POST", "/requests/7/triage"),
    ("manual", "POST", "/requests/7/triage/assessments"),
    ("save", "PATCH", "/triage-drafts/8"),
    ("approve", "POST", "/triage-drafts/8/approve"),
    ("reject", "POST", "/triage-drafts/8/reject"),
    ("abandon", "POST", "/triage-drafts/8/abandon"),
])
def test_review_dispatches_only_the_explicit_action(staff_browser, monkeypatch, action, method, suffix):
    api = Mock(side_effect=[_listing([{"id": 8, "revision": 2, "status": "pending_review"}]), _response(200, {})])
    monkeypatch.setattr("dashboard.views.requests.request", api)
    route = reverse("dashboard:triage_review", args=[7])
    response = staff_browser.post(route, {
        "action": action, "draft_id": "8", "revision": "2", "summary": "Staff checked the case",
        "info_confirmed": "on",
    })
    assert response.status_code == 302
    assert response.url == route
    assert len(api.call_args_list) == 2
    assert api.call_args.args[0] == method
    assert api.call_args.args[1].endswith(suffix)
    if action == "save":
        assert api.call_args.kwargs["json"]["missing_fields"] == []
        assert api.call_args.kwargs["json"]["incomplete"] is False
    if action in ("save", "approve", "reject", "abandon"):
        assert api.call_args.kwargs["json"]["revision"] == 2


@pytest.mark.parametrize(("data", "status", "message"), [
    ({"action": "approve", "draft_id": "9", "revision": "2"}, 400, b"Select a valid draft"),
    ({"action": "approve", "draft_id": "8", "revision": "1"}, 409, b"The draft changed"),
])
def test_review_rejects_foreign_or_stale_drafts_without_a_mutation(staff_browser, monkeypatch, data, status, message):
    api = Mock(return_value=_listing([{"id": 8, "revision": 2, "status": "pending_review"}]))
    monkeypatch.setattr("dashboard.views.requests.request", api)
    response = staff_browser.post(reverse("dashboard:triage_review", args=[7]), data)
    assert response.status_code == status
    assert message in response.content
    api.assert_called_once()


@pytest.mark.parametrize(("status", "message"), [
    (422, b"AI processing was blocked"),
    (500, b"triage service is unavailable"),
])
def test_failed_ai_generation_leaves_manual_assessment_available(staff_browser, monkeypatch, status, message):
    api = Mock(side_effect=[_listing([]), _response(status, {"error": "raw provider details"})])
    monkeypatch.setattr("dashboard.views.requests.request", api)
    page = staff_browser.post(reverse("dashboard:triage_review", args=[7]), {"action": "generate"})
    assert page.status_code == status
    assert message in page.content
    assert b"Write a staff assessment without AI" in page.content
    assert b"raw provider details" not in page.content


def test_review_explains_missing_information_and_legacy_provenance(staff_browser, monkeypatch):
    rows = [
        {"id": 8, "revision": 0, "status": "approved", "origin": "ai", "original_recommendation": None},
        {"id": 9, "revision": 0, "status": "pending_review", "origin": "ai", "incomplete": True,
         "original_recommendation": {"incomplete": True, "missing_fields": ["area"],
                                     "fallback_reason": "invalid_provider_response",
                                     "source": "structured_fallback", "attempted_provider": "openai"}},
    ]
    monkeypatch.setattr("dashboard.views.requests.request", Mock(return_value=_listing(rows)))
    page = staff_browser.get(reverse("dashboard:triage_review", args=[7]))
    assert page.status_code == 200
    for message in (b"Original recommendation unavailable", b"Missing request details: area",
                    b"Insufficient information", b"could not be validated", b"Provider contacted: openai"):
        assert message in page.content


def test_staff_manual_save_and_apply_are_separate_over_real_flask_routes(
    client, staff_browser, monkeypatch
):
    token = provision_staff("triage_tester")
    monkeypatch.setenv("HEATSHIELD_API_TOKEN_TRIAGE_TESTER", token)
    row = SupportRequest(description="Fictional request", category="cooling", area="Bolton", priority="low")
    db.session.add(row)
    db.session.commit()

    def via_flask(method, url, *, headers, timeout, json):
        response = client.open("/api/" + url.split("/api/", 1)[1], method=method, headers=headers, json=json)
        return _response(response.status_code, response.get_json())

    monkeypatch.setattr("dashboard.views.requests.request", via_flask)
    route = reverse("dashboard:triage_review", args=[row.id])
    saved = staff_browser.post(route, {
        "action": "manual", "summary": "Staff confirmed support needs", "category": "welfare",
        "priority": "high", "rationale": "Staff confirmed the situation", "support_option": "Arrange a callback",
    }, follow=True)
    assert saved.status_code == 200
    assert b"Staff-authored assessment" in saved.content
    assert (row.category, row.priority, row.status) == ("cooling", "low", "new")
    draft, = saved.context["drafts"]
    applied = staff_browser.post(route, {
        "action": "approve", "draft_id": draft["id"], "revision": draft["revision"],
    }, follow=True)
    assert applied.status_code == 200
    assert applied.context["drafts"][0]["status"] == "approved"
    assert (row.category, row.priority, row.status) == ("welfare", "high", "new")

@pytest.mark.parametrize("listing", [
    None, {"drafts": {}}, {"drafts": [None]}, {"drafts": ["invalid"]},
    {"drafts": [{"revision": 0, "status": "pending_review"}]},
    {"drafts": [{"id": True, "revision": 0, "status": "pending_review"}]},
    {"drafts": [{"id": 8, "revision": False, "status": "pending_review"}]},
    {"drafts": [{"id": 8, "revision": 0, "status": ["pending_review"]}]},
    {"drafts": [{"id": 8, "revision": 0, "status": "pending_review", "original_recommendation": "invalid"}]},
    {"drafts": [{"id": 8, "revision": 0, "status": "pending_review",
                 "original_recommendation": {"fallback_reason": []}}]},
    {"drafts": [{"id": 8, "revision": 0, "status": "pending_review",
                 "original_recommendation": {"missing_fields": [1]}}]},
    {"request_id": 9, "drafts": []},
    {"drafts": [{"id": 8, "request_id": 9, "revision": 0, "status": "pending_review"}]},
    {"drafts": [{"id": 8, "revision": 0, "status": "pending_review"}] * 2},
])
def test_malformed_triage_listing_prevents_mutations(staff_browser, monkeypatch, listing):
    api = Mock(return_value=_response(200, listing))
    monkeypatch.setattr("dashboard.views.requests.request", api)
    route = reverse("dashboard:triage_review", args=[7])
    result = staff_browser.post(route, {"action": "approve", "draft_id": 8, "revision": 0})
    assert result.status_code == 503
    assert b"unavailable draft list" in result.content
    api.assert_called_once()
    assert api.call_args.args[0] == "GET"


def test_review_distinguishes_unreadable_snapshot_and_keeps_manual_alternative(staff_browser, monkeypatch):
    draft = {"id": 8, "revision": 0, "status": "pending_review", "origin": "ai",
             "original_recommendation": None, "original_snapshot_state": "unreadable"}
    monkeypatch.setattr("dashboard.views.requests.request", Mock(return_value=_listing([draft])))
    result = staff_browser.get(reverse("dashboard:triage_review", args=[7]))
    assert result.status_code == 200
    assert b"stored original recommendation could not be read" in result.content
    assert b"legacy draft" not in result.content
    assert b"Apply saved assessment" not in result.content
    assert b"Abandon draft" in result.content
    assert b"Write a staff assessment without AI" in result.content


def test_review_explains_request_conflict_without_retrying(staff_browser, monkeypatch):
    draft = {"id": 8, "revision": 0, "status": "pending_review", "request_review_current": False}
    api = Mock(side_effect=[_listing([draft]), _response(409, {"code": "request_review_stale"})])
    monkeypatch.setattr("dashboard.views.requests.request", api)
    result = staff_browser.post(reverse("dashboard:triage_review", args=[7]), {
        "action": "approve", "draft_id": 8, "revision": 0,
    })
    assert result.status_code == 409
    assert b"Open the request and save a new assessment" in result.content
    assert b"Apply saved assessment" not in result.content
    assert [call.args[0] for call in api.call_args_list] == ["GET", "POST"]


def test_retired_review_page_shows_read_only_history(staff_browser, monkeypatch):
    api = Mock(return_value=_response(200, {"request_retired": True, "drafts": [{
        "id": 5, "request_id": 7, "revision": 0, "status": "pending_review",
        "summary": "Historical staff assessment", "origin": "staff",
    }]}))
    monkeypatch.setattr("dashboard.views.requests.request", api)
    response = staff_browser.get(reverse("dashboard:triage_review", args=[7]))
    assert response.status_code == 200
    assert b"Historical staff assessment" in response.content
    assert b"merged original is read-only" in response.content
    assert reverse("dashboard:duplicate_history", args=[7]).encode() in response.content
    for action in ("generate", "manual", "save", "approve", "reject", "abandon"):
        assert f'value="{action}"'.encode() not in response.content


def test_dashboard_displays_redaction_and_uses_only_trusted_medical_links(staff_browser, monkeypatch):
    listing = _listing([{"id": 5, "revision": 0, "status": "pending_review", "origin": "ai",
                        "original_recommendation": {"source": "live", "medical_content_redacted": True}}])
    api = Mock(side_effect=[listing, _response(422, {"blocked": True, "filter": "medical_advice", "source": "triage",
        "disclaimer": "<script>private content</script>",
        "redirects": [{"url": "javascript:alert(1)", "name": "untrusted"}],
    })])
    monkeypatch.setattr("dashboard.views.requests.request", api)
    response = staff_browser.post(reverse("dashboard:triage_review", args=[7]), {"action": "generate"})
    assert response.status_code == 422
    assert b"Clinical AI content was removed" in response.content
    assert b"Live AI recommendation" in response.content
    assert b"https://111.nhs.uk/" in response.content
    assert b"javascript:" not in response.content
    assert b"private content" not in response.content
