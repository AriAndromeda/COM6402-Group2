from concurrent.futures import ThreadPoolExecutor
from importlib import import_module

import pytest
from sqlalchemy import event, inspect
from sqlalchemy.exc import SQLAlchemyError

from app import AuditLog, SupportRequest, TriageDraft, app, db, init_db, provision_staff
from test_us11 import accept, file_database, flag_for, submit
from test_us21 import FIELDS


@pytest.mark.parametrize("operation", ["manual", "generate", "edit", "approve", "reject", "abandon"])
def test_combined_retired_original_protection(client, staff_headers, operation):
    first, second = submit(client), submit(client)
    created = client.post(f"/api/requests/{second}/triage/assessments", json=FIELDS | {"category":"cooling"},
                          headers=staff_headers)
    assert created.status_code == 201
    draft = created.json
    path = f"/api/triage-drafts/{draft['id']}"
    assert accept(client, staff_headers, flag_for(client, staff_headers, first, second), first).status_code == 200
    if operation in ("generate", "manual"):
        suffix = "/assessments" if operation == "manual" else ""
        denied = client.post(f"/api/requests/{second}/triage{suffix}", json=FIELDS, headers=staff_headers)
    elif operation == "edit":
        denied = client.patch(path, headers=staff_headers, json={"revision":0, "priority":"critical"})
    else:
        denied = client.post(f"{path}/{operation}", headers=staff_headers, json={"revision":0})
    assert denied.status_code == 409
    assert client.get(path, headers=staff_headers).json == draft
    assert db.session.query(TriageDraft).filter_by(request_id=second).count() == 1


@pytest.mark.parametrize("operation", ["manual", "generate"])
def test_combined_merged_original_guard_checked_after_request_read(file_database, monkeypatch, operation):
    init_db()
    headers = {"Authorization": "Bearer " + provision_staff("cross_story_staff")}
    client = app.test_client()
    first, second = submit(client), submit(client)
    reviewed = flag_for(client, headers, first, second)
    db.session.remove()
    llm = import_module("app.controllers.llm_bp")
    lock = llm._lock_active_request

    def merge_before_lock(request_id):
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(lambda: accept(app.test_client(), headers, reviewed, first)).result(timeout=10)
        assert result.status_code == 200
        return lock(request_id)

    monkeypatch.setattr(llm, "_lock_active_request", merge_before_lock)
    suffix = "/assessments" if operation == "manual" else ""
    assert client.post(f"/api/requests/{second}/triage{suffix}", json=FIELDS, headers=headers).status_code == 409
    assert db.session.query(TriageDraft).filter_by(request_id=second).count() == 0
    assert db.session.query(AuditLog).filter_by(action="triage_assessment_created").count() == 0


def test_combined_active_request_retains_revision_and_request_version_contract(client, staff_headers):
    request_id = submit(client)
    root = f"/api/requests/{request_id}"
    draft = client.post(root+"/triage/assessments", json=FIELDS, headers=staff_headers).json
    path = f"/api/triage-drafts/{draft['id']}"
    assert client.patch(path, headers=staff_headers, json={"priority":"critical"}).status_code == 400
    assert client.patch(path, headers=staff_headers, json={"revision":0,"priority":"medium"}).status_code == 200
    assert client.post(path+"/approve", headers=staff_headers, json={"revision":0}).status_code == 409
    assert client.patch(root, headers=staff_headers, json={"priority":"critical"}).status_code == 200
    denied = client.post(path+"/approve", headers=staff_headers, json={"revision":1})
    assert denied.status_code == 409 and denied.json["code"] == "request_review_stale"
    assert db.session.get(SupportRequest, request_id).priority == "critical"


def test_combined_migration_retry_retains_duplicate_and_triage_history(file_database):
    init_db()
    headers = {"Authorization": "Bearer " + provision_staff("combined_migration_staff")}
    client = app.test_client()
    first, second = submit(client), submit(client)
    draft = client.post(f"/api/requests/{second}/triage/assessments", json=FIELDS, headers=headers).json
    flag_id = flag_for(client, headers, first, second)["id"]
    db.session.remove()
    with file_database.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE booking DROP COLUMN cancellation_reason")
        conn.exec_driver_sql("ALTER TABLE triage_draft DROP COLUMN original_snapshot")
        conn.exec_driver_sql("ALTER TABLE triage_draft DROP COLUMN reviewed_request_updated_at")

    def fail(conn, cursor, statement, params, ctx, many):
        if statement.startswith("ALTER TABLE triage_draft ADD COLUMN reviewed_request_updated_at"):
            raise SQLAlchemyError("Combined migration fault")

    event.listen(file_database, "after_cursor_execute", fail)
    try:
        with pytest.raises(SQLAlchemyError, match="Combined migration fault"):
            init_db()
    finally:
        event.remove(file_database, "after_cursor_execute", fail)
    assert "cancellation_reason" not in {c["name"] for c in inspect(file_database).get_columns("booking")}
    assert "original_snapshot" not in {c["name"] for c in inspect(file_database).get_columns("triage_draft")}
    init_db()
    init_db()
    assert flag_for(client, headers, first, second)["id"] == flag_id
    assert db.session.get(TriageDraft, draft["id"]).summary == FIELDS["summary"]



@pytest.mark.parametrize("field", ["summary", "rationale", "support_option"])
def test_medical_redaction_precedes_immutable_snapshot_and_requires_staff_replacement(
    client, staff_headers, monkeypatch, field,
):
    from medical_advice_filter import DISCLAIMER, scan_medical_advice_output

    request_id = submit(client)
    controller = import_module("app.controllers.llm_bp")
    unsafe = "You should take 250 mg antibiotics every 6 hours."
    suggestion = FIELDS | {field: unsafe, "provider": "openai", "mode": "live", "is_live": True}
    monkeypatch.setattr(controller, "generate_triage_draft", lambda _: suggestion.copy())
    generated = client.post(f"/api/requests/{request_id}/triage", headers=staff_headers)
    assert generated.status_code == 200
    draft_id = generated.json["draft_id"]
    url = f"/api/triage-drafts/{draft_id}"
    draft = client.get(url, headers=staff_headers).json
    original = draft["original_recommendation"]
    assert original["source"] == "live"
    assert original["medical_content_redacted"] is True
    assert original["incomplete"] is True
    assert "clinical_review" in original["missing_fields"]
    assert unsafe not in str(generated.json)
    assert unsafe not in str(draft)
    assert unsafe not in db.session.get(TriageDraft, draft_id).original_snapshot
    for text_field in ("summary", "rationale", "support_option"):
        assert scan_medical_advice_output(original[text_field]).blocked is False
    if field != "support_option":
        assert original[field] == DISCLAIMER

    edited = client.patch(url, headers=staff_headers, json={"revision":0, "incomplete":False, "missing_fields":[]})
    assert edited.status_code == 200
    blocked = client.post(url+"/approve", headers=staff_headers, json={"revision":1})
    assert blocked.status_code == 400
    assert blocked.json["draft"]["original_recommendation"] == original
    assert not db.session.query(AuditLog).filter_by(action="triage_approve", resource_id=draft_id).count()

    reviewed = client.patch(url, headers=staff_headers, json=FIELDS | {
        "revision":1, "summary":"Staff arranged safe welfare support",
        "rationale":"Staff established an access barrier", "support_option":"Arrange transport and a welfare call",
    })
    assert reviewed.status_code == 200
    approved = client.post(url+"/approve", headers=staff_headers, json={"revision":2})
    assert approved.status_code == 200
    assert approved.json["draft"]["original_recommendation"] == original


@pytest.mark.django_db
def test_actual_medical_block_explains_redirects_and_allows_manual_welfare(client, django_user_model, monkeypatch):
    from unittest.mock import Mock
    from django.contrib.auth.models import Group
    from django.test import Client
    from django.urls import reverse
    from medical_advice_filter import DISCLAIMER

    user = django_user_model.objects.create_user(username="medical_review_operator")
    user.groups.add(Group.objects.create(name="Heat Shield Staff"))
    token = provision_staff(user.username)
    monkeypatch.setenv("HEATSHIELD_API_TOKEN_MEDICAL_REVIEW_OPERATOR", token)
    controller = import_module("app.controllers.llm_bp")
    ai = Mock(side_effect=AssertionError("No AI generation for medical prompts or manual assessments"))
    monkeypatch.setattr(controller, "generate_triage_draft", ai)
    request_id = submit(client, description="Please diagnose my symptoms and prescribe treatment", priority="low")
    route = reverse("dashboard:triage_review", args=[request_id])
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(user)

    def flask_transport(method, url, *, headers, timeout, json):
        target = "/api/" + url.split("/api/",1)[1]
        response = client.open(target, method=method, headers=headers, json=json)
        return Mock(status_code=response.status_code, **{"json.return_value":response.get_json()})

    monkeypatch.setattr("dashboard.views.requests.request", flask_transport)
    assert browser.get(route).status_code == 200
    assert browser.post(route, {"action":"generate"}).status_code == 403
    csrf = browser.cookies["csrftoken"].value
    blocked = browser.post(route, {"action":"generate"}, HTTP_X_CSRFTOKEN=csrf)
    assert blocked.status_code == 422
    assert DISCLAIMER in blocked.content.decode()
    assert b'href="https://111.nhs.uk/"' in blocked.content
    assert b"999" in blocked.content
    assert "no-store" in blocked.headers["Cache-Control"]
    assert "Write a staff assessment without AI" in blocked.content.decode()
    assert db.session.query(TriageDraft).filter_by(request_id=request_id).count() == 0

    manual = browser.post(route, FIELDS | {"action":"manual"}, HTTP_X_CSRFTOKEN=csrf, follow=True)
    assert manual.status_code == 200
    assert b"Staff-authored assessment" in manual.content
    record = db.session.get(SupportRequest, request_id)
    assert (record.category, record.priority) == ("cooling", "low")
    stored = db.session.query(TriageDraft).filter_by(request_id=request_id).one()
    assert stored.origin == "staff" and stored.status == "pending_review" and stored.original_snapshot is None
    second_block = browser.post(route, {"action":"generate"}, HTTP_X_CSRFTOKEN=csrf)
    assert second_block.status_code == 422
    ai.assert_not_called()


@pytest.mark.parametrize("point", ["before_audit", "after_audit_sql"])
def test_failed_approval_rolls_back_request_duplicate_flags_booking_and_audit(client, staff_headers, monkeypatch, point):
    from app import Booking, CoolingCentre, DuplicateFlag

    request_id = submit(client, priority="low")
    other_id = submit(client, category="welfare")
    centre = CoolingCentre(name="Fictional Hall", area="Bolton", capacity=8, spaces_available=6)
    db.session.add(centre)
    db.session.flush()
    booking = Booking(request_id=request_id, centre_id=centre.id, booking_date="2030-07-01",
                      booking_time="10:00", spaces_required=2)
    db.session.add(booking)
    db.session.commit()
    centre_id, booking_id = centre.id, booking.id
    draft = client.post(f"/api/requests/{request_id}/triage/assessments", headers=staff_headers, json=FIELDS).json
    url = f"/api/triage-drafts/{draft['id']}"
    db.session.expire_all()
    before = db.session.get(SupportRequest, request_id).to_dict()
    assert db.session.query(DuplicateFlag).count() == 0
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)

    def fail(conn, cursor, statement, params, ctx, many):
        if point == "before_audit" and statement.startswith("UPDATE support_request SET category"):
            raise SQLAlchemyError("Injected approval failure before audit")
        if point == "after_audit_sql" and statement.startswith("INSERT INTO audit_log"):
            raise SQLAlchemyError("Injected approval failure after audit SQL")

    event.listen(db.engine, "after_cursor_execute", fail)
    try:
        result = client.post(url+"/approve", headers=staff_headers, json={"revision":0})
        assert result.status_code == 500
    finally:
        event.remove(db.engine, "after_cursor_execute", fail)
    assert client.get(url, headers=staff_headers).json == draft
    assert db.session.get(SupportRequest, request_id).to_dict() == before
    assert db.session.get(SupportRequest, other_id).category == "welfare"
    assert db.session.get(Booking, booking_id).status == "confirmed"
    assert db.session.get(CoolingCentre, centre_id).spaces_available == 6
    assert db.session.query(DuplicateFlag).count() == 0
    assert db.session.query(AuditLog).filter_by(action="triage_approve").count() == 0
