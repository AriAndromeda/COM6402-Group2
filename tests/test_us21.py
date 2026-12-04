from importlib import import_module
from unittest.mock import Mock

import pytest
import requests
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.exc import SQLAlchemyError

from app import AuditLog, SupportRequest, TriageDraft, app, db, init_db
from llm_adapter import LlmAdapter, LlmConfig


controller = import_module("app.controllers.llm_bp")
FIELDS = {
    "summary": "Staff confirmed a quieter waiting area is needed",
    "category": "welfare", "priority": "high",
    "rationale": "Staff confirmed the access requirement directly",
    "support_option": "Arrange a staff welfare check",
}


def submit(client):
    response = client.post("/api/requests", json={
        "description": "Fictional resident requests an accessible cooling location.",
        "category": "cooling", "area": "Bolton", "priority": "low",
    })
    assert response.status_code == 201
    return response.json["id"]


def test_generated_snapshot_survives_staff_override_and_approval(client, staff_headers, monkeypatch):
    request_id = submit(client)
    monkeypatch.setattr(controller, "generate_triage_draft", lambda data: {
        **FIELDS, "summary": "Original model summary", "incomplete": False,
        "generation_path": "llm_adapter_structured_fallback", "provider": "openai",
        "mode": "live", "model": "fictional", "is_live": True, "simulated": False,
    })
    generated = client.post(f"/api/requests/{request_id}/triage", headers=staff_headers)
    draft_url = f"/api/triage-drafts/{generated.json['draft_id']}"
    draft = client.get(draft_url, headers=staff_headers).json
    original = draft["original_recommendation"]
    assert original["summary"] == "Original model summary"
    assert original["source"] == "structured_fallback"
    assert original["fallback_reason"] == "invalid_provider_response"
    assert original["provider"] == "openai"
    edited = client.patch(draft_url, headers=staff_headers, json=FIELDS | {"revision": draft["revision"]})
    assert edited.status_code == 200
    assert edited.json["draft"]["original_recommendation"] == original
    assert db.session.get(SupportRequest, request_id).category == "cooling"
    assert client.post(f"{draft_url}/approve", headers=staff_headers,
                       json={"revision": draft["revision"]}).status_code == 409
    approved = client.post(f"{draft_url}/approve", headers=staff_headers,
                           json={"revision": edited.json["draft"]["revision"]})
    assert approved.status_code == 200
    assert approved.json["draft"]["original_recommendation"] == original
    assert approved.json["request"]["category"] == "welfare"
    assert approved.json["request"]["status"] == "new"


def test_manual_assessment_is_authorised_audited_and_never_calls_ai(client, staff_headers, monkeypatch):
    request_id = submit(client)
    url = f"/api/requests/{request_id}/triage/assessments"

    unexpected_ai = Mock(side_effect=AssertionError("Manual assessment must not call AI"))
    monkeypatch.setattr(controller, "generate_triage_draft", unexpected_ai)
    assert client.post(url, json=FIELDS).status_code == 401
    response = client.post(url, headers=staff_headers, json=FIELDS)
    assert response.status_code == 201
    assert response.headers["Cache-Control"] == "no-store"
    draft = response.json
    assert draft["origin"] == "staff"
    assert draft["original_recommendation"] is None
    assert draft["status"] == "pending_review"
    assert db.session.get(SupportRequest, request_id).priority == "low"
    assert db.session.query(AuditLog).filter_by(action="triage_assessment_created", resource_id=draft["id"]).count() == 1
    unexpected_ai.assert_not_called()


@pytest.mark.parametrize(("payload", "message"), [
    ([], "Send a JSON object"),
    ({"summary": " "}, "summary must contain"),
    (FIELDS | {"category": "unsupported"}, "category must be one of"),
])
def test_invalid_manual_assessment_leaves_no_draft_or_audit(client, staff_headers, payload, message):
    request_id = submit(client)
    response = client.post(f"/api/requests/{request_id}/triage/assessments", headers=staff_headers, json=payload)
    assert response.status_code == 400
    assert message in response.json["error"]
    assert db.session.query(TriageDraft).count() == 0
    assert db.session.query(AuditLog).count() == 0


def test_manual_assessment_rolls_back_if_audit_insert_fails(client, staff_headers, monkeypatch):
    request_id = submit(client)
    assert client.post("/api/requests/99999/triage/assessments", headers=staff_headers, json=FIELDS).status_code == 404
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)

    def fail_audit(mapper, connection, target):
        if target.action == "triage_assessment_created":
            raise SQLAlchemyError("Injected audit failure")

    event.listen(AuditLog, "before_insert", fail_audit)
    try:
        result = client.post(f"/api/requests/{request_id}/triage/assessments", headers=staff_headers, json=FIELDS)
        assert result.status_code == 500
    finally:
        event.remove(AuditLog, "before_insert", fail_audit)
    assert db.session.query(TriageDraft).count() == 0
    assert db.session.query(AuditLog).count() == 0
    assert db.session.get(SupportRequest, request_id).category == "cooling"


def test_stale_decisions_leave_the_current_draft_unchanged(client, staff_headers):
    request_id = submit(client)
    draft = client.post(f"/api/requests/{request_id}/triage/assessments", headers=staff_headers, json=FIELDS).json
    path = f"/api/triage-drafts/{draft['id']}"
    edited = client.patch(path, headers=staff_headers, json={"priority": "critical", "revision": 0})
    assert edited.status_code == 200
    assert edited.json["draft"]["revision"] == 1
    assert client.patch(path, headers=staff_headers, json={"priority": "low", "revision": 0}).status_code == 409
    for operation in ("approve", "reject", "abandon"):
        assert client.post(f"{path}/{operation}", headers=staff_headers, json={"revision": 0}).status_code == 409
    assert client.get(path, headers=staff_headers).json["priority"] == "critical"
    assert client.get(path, headers=staff_headers).json["status"] == "pending_review"
    rejected = client.post(f"{path}/reject", headers=staff_headers, json={"revision": 1})
    assert rejected.status_code == 200
    assert rejected.json["draft"]["revision"] == 2
    assert db.session.get(SupportRequest, request_id).priority == "low"


def test_incomplete_ai_needs_a_substantive_staff_assessment(client, staff_headers):
    request_id = submit(client)
    assert client.patch(f"/api/requests/{request_id}", headers=staff_headers,
                        json={"description": "Help"}).status_code == 200
    generated = client.post(f"/api/requests/{request_id}/triage", headers=staff_headers)
    assert generated.json["generation_path"] == "incomplete_guard"
    draft_url = f"/api/triage-drafts/{generated.json['draft_id']}"
    flags = client.patch(draft_url, headers=staff_headers, json={
        "revision": 0, "category": "welfare", "incomplete": False, "missing_fields": [],
    })
    assert flags.status_code == 200
    blocked = client.post(f"{draft_url}/approve", headers=staff_headers, json={"revision": 1})
    assert blocked.status_code == 400
    assert blocked.json["draft"]["status"] == "pending_review"
    assessment = client.patch(draft_url, headers=staff_headers, json=FIELDS | {"revision": 1})
    assert assessment.status_code == 200
    accepted = client.post(f"{draft_url}/approve", headers=staff_headers, json={"revision": 2})
    assert accepted.status_code == 200
    assert accepted.json["draft"]["original_recommendation"]["incomplete"] is True


def test_live_recommendation_records_source_without_prompt_or_exception(client, staff_headers, monkeypatch):
    request_id = submit(client)
    monkeypatch.setattr(controller, "generate_triage_draft", lambda data: {
        **FIELDS, "generation_path": "llm_adapter_json", "provider": "openai",
        "attempted_provider": "openai", "mode": "live", "is_live": True,
        "fallback_reason": "unrecognised provider diagnostic", "prompt_echo": "internal prompt",
    })
    generated = client.post(f"/api/requests/{request_id}/triage", headers=staff_headers)
    assert generated.status_code == 200
    result = client.get(f"/api/triage-drafts/{generated.json['draft_id']}", headers=staff_headers)
    assert result.json["original_recommendation"]["source"] == "live"
    assert result.json["original_recommendation"]["attempted_provider"] == "openai"
    assert result.json["original_recommendation"]["fallback_reason"] is None
    assert b"internal prompt" not in result.data
    assert b"unrecognised provider diagnostic" not in result.data
    assert client.get(f"/api/triage-drafts/{generated.json['draft_id']}").status_code == 401


def test_provider_timeout_keeps_safe_attempt_details_but_labels_fallback(client, staff_headers, monkeypatch):
    request_id = submit(client)
    adapter = LlmAdapter(LlmConfig(provider="openai", api_key="fictional-key", allow_external=True))
    monkeypatch.setattr(adapter, "_generate_openai", Mock(side_effect=requests.Timeout("private timeout details")))
    monkeypatch.setattr("triage.get_adapter", lambda: adapter)
    generated = client.post(f"/api/requests/{request_id}/triage", headers=staff_headers)
    assert generated.status_code == 200
    draft = client.get(f"/api/triage-drafts/{generated.json['draft_id']}", headers=staff_headers)
    snapshot = draft.json["original_recommendation"]
    assert snapshot["attempted_provider"] == "openai"
    assert snapshot["source"] == "structured_fallback"
    assert snapshot["fallback_reason"] == "timeout"
    assert b"private timeout details" not in draft.data


def test_legacy_sqlite_upgrade_is_repeatable_and_never_invents_an_original(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'legacy.db').as_posix()}")
    with app.app_context():
        monkeypatch.setitem(db.engines, None, engine)
        try:
            db.metadata.create_all(engine)
            request = SupportRequest(description="Legacy fictional request", category="cooling", area="Bolton")
            db.session.add(request)
            db.session.flush()
            draft = TriageDraft(request_id=request.id, **FIELDS)
            db.session.add(draft)
            db.session.commit()
            draft_id = draft.id
            db.session.remove()
            with engine.begin() as connection:
                for name in ("origin", "original_snapshot", "reviewed_request_updated_at", "revision"):
                    connection.exec_driver_sql(f"ALTER TABLE triage_draft DROP COLUMN {name}")

            def fail_migration(connection, cursor, statement, parameters, context, executemany):
                if statement.startswith("ALTER TABLE triage_draft ADD COLUMN original_snapshot"):
                    raise SQLAlchemyError("Injected SQLite migration failure")

            event.listen(engine, "after_cursor_execute", fail_migration)
            try:
                with pytest.raises(SQLAlchemyError, match="Injected SQLite migration failure"):
                    init_db()
            finally:
                event.remove(engine, "after_cursor_execute", fail_migration)
            columns = {column["name"] for column in inspect(engine).get_columns("triage_draft")}
            assert not columns.intersection({"origin", "original_snapshot", "revision"})
            init_db()
            init_db()
            preserved = db.session.get(TriageDraft, draft_id)
            assert preserved.summary == FIELDS["summary"]
            assert preserved.origin == "ai"
            assert preserved.revision == 0
            assert preserved.reviewed_request_updated_at is None
            assert preserved.to_dict()["original_recommendation"] is None
            preserved.original_snapshot = "{malformed"
            assert preserved.to_dict()["original_recommendation"] is None
            preserved.original_snapshot = "[]"
            assert preserved.to_dict()["original_recommendation"] is None
        finally:
            db.session.remove()
            engine.dispose()

@pytest.mark.parametrize("revision", [None, -1, True, False, 0.5, "0", [], {}])
@pytest.mark.parametrize("action", ["edit", "approve", "reject", "abandon"])
def test_review_api_rejects_invalid_revision_without_writes(client, staff_headers, revision, action):
    request_id = submit(client)
    opened = client.post(f"/api/requests/{request_id}/triage/assessments", headers=staff_headers, json=FIELDS)
    url = f"/api/triage-drafts/{opened.json['id']}"
    payload = {"revision": revision, "priority": "critical"}
    if action == "edit":
        result = client.patch(url, headers=staff_headers, json=payload)
    else:
        result = client.post(f"{url}/{action}", headers=staff_headers, json=payload)
    assert result.status_code == 400
    assert "non-negative integer" in result.json["error"]
    assert client.get(url, headers=staff_headers).json == opened.json
    assert db.session.get(SupportRequest, request_id).priority == "low"
    assert db.session.query(AuditLog).count() == 1


@pytest.mark.parametrize("action", ["edit", "approve", "reject", "abandon"])
def test_review_api_requires_revision(client, staff_headers, action):
    request_id = submit(client)
    opened = client.post(f"/api/requests/{request_id}/triage/assessments", headers=staff_headers, json=FIELDS)
    url = f"/api/triage-drafts/{opened.json['id']}"
    payload = {"priority": "critical"}
    result = (
        client.patch(url, headers=staff_headers, json=payload)
        if action == "edit" else client.post(f"{url}/{action}", headers=staff_headers, json=payload)
    )
    assert result.status_code == 400
    assert client.get(url, headers=staff_headers).json == opened.json
    assert db.session.query(AuditLog).count() == 1


@pytest.mark.parametrize("change", ["case", "spacing", "punctuation", "restored", "blank_content", "partial"])
def test_incomplete_placeholder_requires_replacement_text_in_every_assessment_field(client, staff_headers, change):
    request_id = submit(client)
    route = f"/api/requests/{request_id}"
    assert client.patch(route, headers=staff_headers, json={"description": "Help"}).status_code == 200
    generated = client.post(f"{route}/triage", headers=staff_headers)
    url = f"/api/triage-drafts/{generated.json['draft_id']}"
    original = client.get(url, headers=staff_headers).json["original_recommendation"]
    fields = ("summary", "rationale", "support_option")
    if change == "restored":
        assert client.patch(url, headers=staff_headers, json=FIELDS | {"revision": 0}).status_code == 200
        replacement = {field: original[field] for field in fields}
        revision = 1
    else:
        revision = 0
        replacement = {
            "case": {field: original[field].swapcase() for field in fields},
            "spacing": {field: original[field].replace(" ", "  ") for field in fields},
            "punctuation": {field: original[field] + "!!" for field in fields},
            "blank_content": dict.fromkeys(fields, "!!!"),
            "partial": {"summary": FIELDS["summary"]},
        }[change]
    data = replacement | {"revision": revision, "incomplete": False, "missing_fields": []}
    assert client.patch(url, headers=staff_headers, json=data).status_code == 200
    denied = client.post(f"{url}/approve", headers=staff_headers, json={"revision": revision + 1})
    assert denied.status_code == 400
    assert denied.json["draft"]["status"] == "pending_review"
    assert denied.json["draft"]["original_recommendation"] == original
    assert db.session.get(SupportRequest, request_id).priority == "low"
    assert not db.session.query(AuditLog).filter_by(action="triage_approve").count()


@pytest.mark.parametrize("stored", ["[encrypted]", "{}", None])
def test_unavailable_original_explained_without_exposing_storage(client, staff_headers, stored):
    request_id = submit(client)
    generated = client.post(f"/api/requests/{request_id}/triage", headers=staff_headers)
    draft = db.session.get(TriageDraft, generated.json["draft_id"])
    draft.original_snapshot = stored
    if stored is None:
        draft.reviewed_request_updated_at = None
    db.session.commit()
    url = f"/api/triage-drafts/{draft.id}"
    read = client.get(url, headers=staff_headers).json
    assert read["original_snapshot_state"] == ("missing" if stored is None else "unreadable")
    assert read["original_recommendation"] is None
    assert "original_snapshot" not in read
    outcome = client.post(f"{url}/approve", headers=staff_headers, json={"revision": 0})
    assert outcome.status_code == (409 if stored is None else 400)
    assert client.post(f"{url}/abandon", headers=staff_headers, json={"revision": 0}).status_code == 200
    manual_url = f"/api/requests/{request_id}/triage/assessments"
    replacement = client.post(manual_url, headers=staff_headers, json=FIELDS)
    assert replacement.status_code == 201
    assert replacement.json["origin"] == "staff"
    assert client.post(
        f"/api/triage-drafts/{replacement.json['id']}/approve", headers=staff_headers, json={"revision": 0},
    ).status_code == 200


def test_request_update_wins_while_approval_is_waiting_to_claim_draft(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, current_thread

    from app import provision_staff

    engine = create_engine(f"sqlite:///{(tmp_path / 'approval_race.db').as_posix()}")
    approval_waiting, release = Event(), Event()
    approval_connections, request_connections = [], []

    def pause_approval(conn, cursor, statement, parameters, context, executemany):
        statement = statement.lower()
        if current_thread().name.startswith("approval") and statement.startswith("update triage_draft"):
            approval_connections.append(conn.connection.driver_connection)
            approval_waiting.set()
            assert release.wait(8)
        elif statement.startswith("update support_request"):
            request_connections.append(conn.connection.driver_connection)

    with app.app_context():
        monkeypatch.setitem(db.engines, None, engine)
        init_db()
        headers = {"Authorization": f"Bearer {provision_staff('request_race_staff')}"}
        client = app.test_client()
        request_id = submit(client)
        request_url = f"/api/requests/{request_id}"
        saved = client.post(f"{request_url}/triage/assessments", headers=headers, json=FIELDS)
        url = f"/api/triage-drafts/{saved.json['id']}"

        def approve_in_worker():
            with app.test_client() as worker_client:
                return worker_client.post(f"{url}/approve", headers=headers, json={"revision": 0})

        event.listen(engine, "before_cursor_execute", pause_approval)
        try:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="approval") as pool:
                future = pool.submit(approve_in_worker)
                try:
                    assert approval_waiting.wait(8)
                    update = client.patch(request_url, headers=headers, json={"priority": "critical"})
                    assert update.status_code == 200
                finally:
                    release.set()
                stale = future.result(timeout=10)
            assert approval_connections[0] is not request_connections[0]
            assert stale.status_code == 409
            assert stale.json["code"] == "request_review_stale"
            assert client.get(url, headers=headers).json == saved.json
            assert client.get(f"{request_url}/triage/drafts", headers=headers).json["drafts"][0]["request_review_current"] is False
            assert client.get(request_url, headers=headers).json["priority"] == "critical"
            assert db.session.query(AuditLog).filter_by(action="triage_approve").count() == 0
            assert client.patch(url, headers=headers, json={"revision": 0, "rationale": "Old review edited"}).status_code == 200
            still_stale = client.post(f"{url}/approve", headers=headers, json={"revision": 1})
            assert still_stale.status_code == 409
            reviewed = client.get(request_url, headers=headers).json
            assert reviewed["priority"] == "critical"
            renewed = client.post(
                f"{request_url}/triage/assessments", headers=headers,
                json=FIELDS | {"priority": "critical", "rationale": "Staff reviewed the updated critical priority"},
            )
            final = client.post(f"/api/triage-drafts/{renewed.json['id']}/approve", headers=headers, json={"revision": 0})
            assert final.status_code == 200
            assert final.json["request"]["priority"] == "critical"
        finally:
            event.remove(engine, "before_cursor_execute", pause_approval)
            db.session.remove()
            engine.dispose()
