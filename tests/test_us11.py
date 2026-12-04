from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from importlib import import_module
from threading import Barrier, current_thread

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

import app as flask_app
from app import AuditLog, Booking, CoolingCentre, DuplicateFlag, SupportRequest, TriageDraft, app, db


QUEUE = "/api/duplicate-flags"


def submit(client, name="Ada O'Neil", **values):
    payload = {"area": "Bolton & Bury", "category": "cooling", "description": "Cooling advice"}
    if name is not None:
        payload["requester_name"] = name
    response = client.post("/api/requests", json=payload | values)
    assert response.status_code == 201
    assert "requester_name" not in response.json
    return response.json["id"]


def flag_for(client, headers, first, second):
    response = client.get(QUEUE, headers=headers)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    return next(flag for flag in response.json if [row["id"] for row in flag["requests"]] == [first, second])


def test_detection_requires_three_normalised_fields_and_keeps_names_private(client, staff_headers):
    first = submit(client, "  Ada   O'Neil ")
    submit(client, area="Bolton &amp; Bury")
    submit(client, category="medical")
    submit(client, "Another person")
    submit(client, area="\u200b")
    submit(client, area="\u200b")
    submit(client, None)
    submit(client, None)
    second = submit(client, "ADA O'NEIL", area=" BOLTON & BURY ")

    flag = flag_for(client, staff_headers, first, second)
    assert set(flag["matched_fields"]) == {"requester_name", "area", "category"}
    assert len(client.get(QUEUE, headers=staff_headers).json) == 1
    assert client.get(QUEUE).status_code == 401
    for url in ("/api/requests", f"/api/requests/{first}"):
        assert client.get(url).status_code == 401
        listing = client.get(url, headers=staff_headers)
        assert listing.status_code == 200
        assert "requester_name" not in listing.get_data(as_text=True)


def test_database_rejects_self_reversed_and_repeated_pairs(client, staff_headers):
    first, second = submit(client), submit(client)
    for left, right in ((first, first), (second, first), (first, second)):
        with pytest.raises(IntegrityError):
            with db.session.begin_nested():
                db.session.add(DuplicateFlag(left_id=left, right_id=right, justification="Test constraint"))
                db.session.flush()
    assert [flag["request_ids"] for flag in client.get(QUEUE, headers=staff_headers).json] == [[first, second]]


@pytest.mark.parametrize("name", [" ", 42, "x" * 121, "\u200b\u2060", "Ada\x00"])
def test_invalid_supplied_names_are_rejected(client, name):
    response = client.post("/api/requests", json={
        "area": "Bolton", "category": "cooling", "description": "Request", "requester_name": name,
    })
    assert response.status_code == 400


def test_rejection_requires_reason_and_audits_actor_once(client, staff_headers):
    first, second = submit(client), submit(client)
    flag = flag_for(client, staff_headers, first, second)
    url = f"{QUEUE}/{flag['id']}/reject"
    assert client.post(url, json={"reason": " "}, headers=staff_headers).status_code == 400
    assert client.post(url, json={"reason": "Different households"}, headers=staff_headers).status_code == 200
    assert client.post(url, json={"reason": "Do not overwrite"}, headers=staff_headers).status_code == 409
    saved = client.get(f"{QUEUE}/{flag['id']}", headers=staff_headers).json
    assert saved["decision"] == "rejected"
    assert saved["reason"] == "Different households"
    assert saved["decided_at"]
    audit = db.session.query(AuditLog).filter_by(action="duplicate_rejected", resource_id=flag["id"]).one()
    assert audit.staff_user_id == saved["decided_by_staff_id"]
    assert len(client.get("/api/requests", headers=staff_headers).json) == 2


def test_sensitive_fields_are_encrypted_when_configured(client, staff_headers, monkeypatch):
    fernet = Fernet(Fernet.generate_key())
    monkeypatch.setattr(flask_app, "encrypt_field", lambda value: (
        fernet.encrypt(value.encode()).decode() if value is not None else None
    ))
    monkeypatch.setattr(flask_app, "decrypt_field", lambda value: (
        fernet.decrypt(value.encode()).decode() if value is not None else None
    ))
    first, second = submit(client), submit(client)
    assert db.session.get(SupportRequest, first).requester_name != "Ada O'Neil"
    flag = flag_for(client, staff_headers, first, second)
    assert flag["requests"][0]["requester_name"] == "Ada O'Neil"
    url = f"{QUEUE}/{flag['id']}"
    assert client.post(f"{url}/reject", headers=staff_headers, json={"reason": "Different people"}).status_code == 200
    assert db.session.get(DuplicateFlag, flag["id"]).reason != "Different people"
    assert client.get(url, headers=staff_headers).json["reason"] == "Different people"


def test_merge_keeps_original_data_and_explicitly_releases_one_booking(client, staff_headers, monkeypatch):
    first = submit(client, description="a" * 500, priority="high")
    second = submit(client, description="b" * 500, priority="critical")
    assert client.patch(
        f"/api/requests/{second}",
        headers=staff_headers,
        json={"status": "in progress"},
    ).status_code == 200
    source = db.session.get(SupportRequest, second)
    source.first_started_at = datetime(2030, 7, 1, 9, tzinfo=timezone.utc)
    centre = CoolingCentre(name="Hall", area="Bolton", capacity=8, spaces_available=4)
    db.session.add(centre)
    db.session.flush()
    bookings = [
        Booking(request_id=request_id, centre_id=centre.id, booking_date="2030-07-01",
                booking_time="10:00", spaces_required=2)
        for request_id in (first, second)
    ]
    draft = TriageDraft(request_id=second, summary="Original draft", category="cooling",
                        priority="high", rationale="Recorded", support_option="Cooling")
    db.session.add_all([*bookings, draft])
    db.session.commit()
    exact_source = client.get(f"/api/requests/{second}?include=first_started_at", headers=staff_headers).json
    flag = flag_for(client, staff_headers, first, second)
    assert [row["priority"] for row in flag["requests"]] == ["high", "critical"]
    assert [row["status"] for row in flag["requests"]] == ["new", "in progress"]
    assert [row["bookings"][0]["id"] for row in flag["requests"]] == [booking.id for booking in bookings]

    accept = f"{QUEUE}/{flag['id']}/accept"
    assert client.post(accept, json={"canonical_id": first}).status_code == 401
    assert client.post(accept, json={
        "canonical_id": first, "review_token": flag["review_token"],
    }, headers=staff_headers).status_code == 200
    assert client.post(accept, json={"canonical_id": second}, headers=staff_headers).status_code == 409
    assert client.get(f"/api/requests/{second}?include=first_started_at", headers=staff_headers).json == exact_source
    assert [row["id"] for row in client.get("/api/requests", headers=staff_headers).json] == [first]
    assert db.session.get(TriageDraft, draft.id).request_id == second
    assert centre.spaces_available == 4
    assert all(booking.status == "confirmed" for booking in bookings)
    assert client.post("/api/bookings", json={
        "request_id": second, "centre_id": centre.id, "booking_date": "2030-07-01",
        "booking_time": "11:00", "spaces_required": 1,
    }, headers=staff_headers).status_code == 409
    history = client.get(f"/api/requests/{first}/duplicate-history", headers=staff_headers).json
    assert [row["description"] for row in history["requests"]] == ["a" * 500, "b" * 500]
    assert history["requests"][1]["triage_drafts"][0]["id"] == draft.id
    assert client.patch(f"/api/requests/{first}", headers=staff_headers, json={
        "description": "Updated after reviewing both submissions",
    }).status_code == 200
    updated_history = client.get(f"/api/requests/{first}/duplicate-history", headers=staff_headers).json
    assert updated_history["requests"][0]["description"] == "Updated after reviewing both submissions"
    assert updated_history["requests"][0]["original_at_merge"]["description"] == "a" * 500
    release = f"/api/requests/{first}/duplicate-history/bookings/{bookings[1].id}/cancel"
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)

    def fail_cancellation_audit(mapper, connection, target):
        if target.action == "duplicate_booking_cancelled":
            raise SQLAlchemyError("Forced booking cancellation audit failure")

    event.listen(AuditLog, "before_insert", fail_cancellation_audit)
    try:
        response = client.post(release, json={"reason": "Duplicate reservation"}, headers=staff_headers)
        assert response.status_code == 500
    finally:
        event.remove(AuditLog, "before_insert", fail_cancellation_audit)
    assert centre.spaces_available == 4
    assert bookings[1].status == "confirmed"
    assert client.post(release, json={"reason": "Duplicate reservation"}, headers=staff_headers).status_code == 200
    assert client.post(release, json={"reason": "Retry"}, headers=staff_headers).status_code == 409
    assert centre.spaces_available == 6
    assert bookings[1].status == "cancelled"
    assert bookings[1].request_id == second
    booking_url = f"/api/bookings/{bookings[1].id}"
    assert client.get(booking_url).status_code == 401
    booking_response = client.get(booking_url, headers=staff_headers)
    assert booking_response.status_code == 200
    assert "cancellation_reason" not in booking_response.json
    assert db.session.get(SupportRequest, second).merged_into_id == first
    assert client.patch(f"/api/requests/{second}", json={"status": "completed"}, headers=staff_headers).status_code == 409
    assert client.delete(f"/api/requests/{first}", headers=staff_headers).status_code == 409
    assert client.post(f"/api/requests/{second}/triage", headers=staff_headers).status_code == 409
    for action in ("reject", "abandon"):
        assert client.post(f"/api/triage-drafts/{draft.id}/{action}", headers=staff_headers, json={"revision": 0}).status_code == 409
    assert db.session.get(TriageDraft, draft.id).status == "pending_review"
    final_release = f"/api/requests/{first}/duplicate-history/bookings/{bookings[0].id}/cancel"
    assert client.post(final_release, json={"reason": "Last booking"}, headers=staff_headers).status_code == 409


def accept(client, headers, flag, canonical):
    return client.post(f"{QUEUE}/{flag['id']}/accept", headers=headers, json={
        "canonical_id": canonical, "review_token": flag["review_token"],
    })


def test_stale_review_rejects_changes_and_refreshes_comparison(client, staff_headers):
    first, second = submit(client), submit(client)
    flag = flag_for(client, staff_headers, first, second)
    assert client.patch(f"/api/requests/{second}", headers=staff_headers, json={"priority": "critical"}).status_code == 200
    assert accept(client, staff_headers, flag, first).status_code == 409
    updated_flag = flag_for(client, staff_headers, first, second)
    assert updated_flag["review_token"] != flag["review_token"]
    assert client.patch(f"/api/requests/{second}", headers=staff_headers, json={"area": "Elsewhere"}).status_code == 200
    assert client.get(QUEUE, headers=staff_headers).json == []
    assert accept(client, staff_headers, updated_flag, first).status_code == 409
    assert len(client.get("/api/requests", headers=staff_headers).json) == 2


def test_successive_merges_keep_flat_history_and_supersede_source_flags(client, staff_headers):
    first, second, third = submit(client), submit(client), submit(client)
    initial = flag_for(client, staff_headers, first, second)
    obsolete = flag_for(client, staff_headers, second, third)
    assert accept(client, staff_headers, initial, first).status_code == 200
    assert accept(client, staff_headers, obsolete, second).status_code == 409
    next_review = flag_for(client, staff_headers, first, third)
    assert [row["id"] for row in next_review["requests"][0]["originals"]] == [second]
    assert accept(client, staff_headers, next_review, third).status_code == 200
    history = client.get(f"/api/requests/{second}/duplicate-history", headers=staff_headers).json
    assert [row["id"] for row in history["requests"]] == [third, first, second]
    assert db.session.get(SupportRequest, second).merged_into_id == third


def test_rejected_pair_cannot_be_merged_through_another_request(client, staff_headers):
    first, second, third = submit(client), submit(client), submit(client)
    rejected = flag_for(client, staff_headers, second, third)
    assert client.post(f"{QUEUE}/{rejected['id']}/reject", json={"reason": "Different people"},
                       headers=staff_headers).status_code == 200
    assert accept(client, staff_headers, flag_for(client, staff_headers, first, second), first).status_code == 200
    result = accept(client, staff_headers, flag_for(client, staff_headers, first, third), first)
    assert result.status_code == 409
    assert db.session.get(SupportRequest, third).merged_into_id is None


def test_merge_rolls_back_links_and_flag_when_audit_fails(client, staff_headers, monkeypatch):
    first, second = submit(client), submit(client)
    flag = flag_for(client, staff_headers, first, second)
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)

    def fail_audit(mapper, connection, target):
        if target.action == "duplicate_accepted":
            raise SQLAlchemyError("Forced audit failure")

    event.listen(AuditLog, "before_insert", fail_audit)
    try:
        assert accept(client, staff_headers, flag, first).status_code == 500
    finally:
        event.remove(AuditLog, "before_insert", fail_audit)
    assert db.session.get(SupportRequest, second).merged_into_id is None
    assert db.session.get(DuplicateFlag, flag["id"]).decision == "pending"
    assert accept(client, staff_headers, flag, first).status_code == 200


@pytest.fixture
def file_database(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'us11.sqlite3').as_posix()}")
    monkeypatch.setitem(app.config, "TESTING", True)
    with app.app_context():
        monkeypatch.setitem(db.engines, None, engine)
        try:
            yield engine
        finally:
            db.session.remove()
            engine.dispose()


def test_concurrent_submissions_and_decisions_are_serialised(file_database):
    flask_app.init_db()
    headers = {"Authorization": f"Bearer {flask_app.provision_staff('duplicate_reviewer')}"}
    barrier = Barrier(2, timeout=10)

    def submit_at_once(_):
        barrier.wait()
        return submit(app.test_client())

    def decide_at_once(action):
        barrier.wait()
        body = {"reason": "Different households"} if action == "reject" else {
            "canonical_id": first, "review_token": flag["review_token"],
        }
        return app.test_client().post(f"{QUEUE}/{flag['id']}/{action}", json=body, headers=headers).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = sorted(pool.map(submit_at_once, range(2)))
        flag = flag_for(app.test_client(), headers, first, second)
        assert len(app.test_client().get(QUEUE, headers=headers).json) == 1
        assert sorted(pool.map(decide_at_once, ("accept", "reject"))) == [200, 409]
    assert db.session.query(AuditLog).filter_by(resource_type="duplicate_flag", resource_id=flag["id"]).count() == 1
    decision = db.session.get(DuplicateFlag, flag["id"]).decision
    assert (db.session.get(SupportRequest, second).merged_into_id == first) == (decision == "accepted")


def test_concurrent_booking_releases_restore_capacity_only_once(file_database):
    flask_app.init_db()
    headers = {"Authorization": f"Bearer {flask_app.provision_staff('booking_reviewer')}"}
    client = app.test_client()
    first, second = submit(client), submit(client)
    centre = CoolingCentre(name="Hall", area="Bolton", capacity=10, spaces_available=4)
    db.session.add(centre)
    db.session.flush()
    bookings = [
        Booking(request_id=request_id, centre_id=centre.id, booking_date="2030-07-01",
                booking_time=f"{hour}:00", spaces_required=2)
        for request_id, hour in ((first, 10), (second, 10), (second, 11))
    ]
    db.session.add_all(bookings)
    db.session.commit()
    centre_id, booking_id = centre.id, bookings[1].id
    assert accept(client, headers, flag_for(client, headers, first, second), first).status_code == 200
    url = f"/api/requests/{first}/duplicate-history/bookings/{booking_id}/cancel"
    barrier = Barrier(2, timeout=10)

    def cancel(_):
        barrier.wait()
        return app.test_client().post(url, headers=headers, json={"reason": "Duplicate"}).status_code

    db.session.remove()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(cancel, range(2))) == [200, 409]
    assert db.session.get(CoolingCentre, centre_id).spaces_available == 6
    assert db.session.get(Booking, booking_id).status == "cancelled"
    assert db.session.query(AuditLog).filter_by(action="duplicate_booking_cancelled", resource_id=booking_id).count() == 1


def test_demo_booking_neither_releases_capacity_nor_qualifies_as_backup(client, staff_headers):
    first, second = submit(client), submit(client)
    centre = CoolingCentre(name="Hall", area="Bolton", capacity=8, spaces_available=4)
    db.session.add(centre)
    db.session.flush()
    live, demo = [
        Booking(request_id=request_id, centre_id=centre.id, booking_date="2030-07-01",
                booking_time="10:00", spaces_required=2)
        for request_id in (first, second)
    ]
    db.session.add_all([live, demo])
    db.session.flush()
    connection = db.session.connection()
    connection.exec_driver_sql("ALTER TABLE booking ADD COLUMN seeded BOOLEAN DEFAULT 0")
    connection.exec_driver_sql("UPDATE booking SET seeded = 1 WHERE id = ?", (demo.id,))
    db.session.commit()
    assert accept(client, staff_headers, flag_for(client, staff_headers, first, second), first).status_code == 200
    history_url = f"/api/requests/{first}/duplicate-history"
    assert client.get(history_url, headers=staff_headers).json["can_release_booking"] is False
    for booking in (live, demo):
        response = client.post(f"{history_url}/bookings/{booking.id}/cancel",
                               json={"reason": "Redundant"}, headers=staff_headers)
        assert response.status_code == 409
    assert centre.spaces_available == 4


def test_review_history_survives_supervisor_bulk_purge(client, staff_headers):
    first, second = submit(client), submit(client)
    flag = flag_for(client, staff_headers, first, second)
    assert accept(client, staff_headers, flag, first).status_code == 200
    supervisor = flask_app.provision_staff("duplicate_supervisor", "supervisor")
    response = client.delete("/api/supervisor/purge", headers={"Authorization": f"Bearer {supervisor}"})
    assert response.status_code == 409
    assert db.session.get(SupportRequest, second).merged_into_id == first
    assert db.session.get(DuplicateFlag, flag["id"]).decision == "accepted"


def test_malformed_flag_actions_do_not_resolve_the_flag(client, staff_headers):
    first, second = submit(client), submit(client)
    flag = flag_for(client, staff_headers, first, second)
    route = f"{QUEUE}/{flag['id']}"
    assert client.get(f"{QUEUE}/99999", headers=staff_headers).status_code == 404
    missing = client.post(f"{QUEUE}/99999/reject", json={"reason": "Different"}, headers=staff_headers)
    assert missing.status_code == 404
    assert missing.json["error"] == "Duplicate flag not found"
    malformed = client.post(f"{route}/accept", json=["invalid"], headers=staff_headers)
    assert malformed.status_code == 400
    for invalid in (True, str(first), 99999):
        response = client.post(f"{route}/accept", headers=staff_headers, json={
            "canonical_id": invalid, "review_token": flag["review_token"],
        })
        assert response.status_code == 400
        assert "two requests" in response.json["error"]
    assert client.get(route, headers=staff_headers).json["decision"] == "pending"
    assert db.session.query(AuditLog).filter_by(resource_type="duplicate_flag").count() == 0


def test_public_submission_cannot_assign_a_canonical_link(client, staff_headers):
    response = client.post("/api/requests", json={
        "area": "Bolton", "category": "cooling", "description": "Cooling advice", "merged_into_id": 1,
    })
    assert response.status_code == 400
    assert response.json["error"] == "Cannot set merged_into_id"
    assert client.get("/api/requests", headers=staff_headers).json == []


def test_failed_flag_insert_rolls_back_submitted_request(client, staff_headers, monkeypatch):
    first = submit(client)
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)

    def fail_flag(mapper, connection, target):
        raise SQLAlchemyError("Injected flag insert failure")

    event.listen(DuplicateFlag, "before_insert", fail_flag)
    try:
        response = client.post("/api/requests", json={
            "area": "Bolton & Bury", "category": "cooling", "description": "Retry",
            "requester_name": "Ada O'Neil",
        })
        assert response.status_code == 500
        assert response.json == {"error": "Internal server error"}
    finally:
        event.remove(DuplicateFlag, "before_insert", fail_flag)
    assert [row["id"] for row in client.get("/api/requests", headers=staff_headers).json] == [first]
    assert client.get(QUEUE, headers=staff_headers).json == []
    second = submit(client, description="Retry")
    assert flag_for(client, staff_headers, first, second)["decision"] == "pending"


def test_history_ignores_a_corrupt_snapshot_and_reports_an_orphaned_link(client, staff_headers):
    first, second = submit(client, description="Keep this text"), submit(client, description="Original text")
    assert accept(client, staff_headers, flag_for(client, staff_headers, first, second), first).status_code == 200
    assert client.get("/api/requests/99999/duplicate-history", headers=staff_headers).status_code == 404
    # Simulate legacy data damaged outside the application rather than bypassing its archive guards.
    db.session.get(SupportRequest, first).original_at_merge = "not JSON"
    db.session.commit()
    route = f"/api/requests/{second}/duplicate-history"
    history = client.get(route, headers=staff_headers).json
    assert [row["description"] for row in history["requests"]] == ["Keep this text", "Original text"]
    assert history["requests"][0]["original_at_merge"] is None
    response = client.delete(f"/api/requests/{second}", headers=staff_headers)
    assert response.status_code == 409
    assert response.json["error"] == "Merged originals are retained"
    db.session.get(SupportRequest, second).merged_into_id = 99999
    db.session.commit()
    response = client.get(route, headers=staff_headers)
    assert response.status_code == 404
    assert response.json["error"] == "Canonical request not found"
    assert client.get(f"/api/requests/{second}", headers=staff_headers).json["description"] == "Original text"


def test_queue_excludes_orphaned_pending_flags(client, staff_headers):
    first, second = submit(client), submit(client)
    flag = flag_for(client, staff_headers, first, second)
    # An external legacy import can leave a flag pointing to a missing row.
    db.session.get(DuplicateFlag, flag["id"]).right_id = 99999
    db.session.commit()
    assert client.get(QUEUE, headers=staff_headers).json == []
    result = accept(client, staff_headers, flag, first)
    assert result.status_code == 409
    assert result.json["error"] == "These requests no longer match"
    assert db.session.get(SupportRequest, second).merged_into_id is None


def test_booking_release_validates_input_membership_and_capacity(client, staff_headers):
    first, second = submit(client), submit(client)
    unrelated = submit(client, "Different person")
    centre = CoolingCentre(name="Hall", area="Bolton", capacity=8, spaces_available=7)
    db.session.add(centre)
    db.session.flush()
    bookings = [
        Booking(request_id=request_id, centre_id=centre.id, booking_date="2030-07-01",
                booking_time="10:00", spaces_required=2)
        for request_id in (first, second, unrelated)
    ]
    db.session.add_all(bookings)
    db.session.commit()
    assert accept(client, staff_headers, flag_for(client, staff_headers, first, second), first).status_code == 200

    def cancel(owner, booking, reason):
        url = f"/api/requests/{owner}/duplicate-history/bookings/{booking}/cancel"
        return client.post(url, headers=staff_headers, json={"reason": reason})

    assert cancel(first, bookings[1].id, " ").status_code == 400
    assert cancel(second, bookings[1].id, "Redundant").status_code == 409
    assert cancel(first, bookings[2].id, "Outside group").status_code == 404
    response = cancel(first, bookings[1].id, "Redundant")
    assert response.status_code == 409
    assert "capacity is inconsistent" in response.json["error"]
    assert centre.spaces_available == 7
    assert all(booking.status == "confirmed" for booking in bookings)
    assert db.session.query(AuditLog).filter_by(action="duplicate_booking_cancelled").count() == 0


@pytest.mark.parametrize("operation", ["status", "draft_generation", "draft_close", "draft_edit", "draft_approve"])
def test_inflight_operations_cannot_write_after_a_merge(file_database, monkeypatch, operation):
    flask_app.init_db()
    headers = {"Authorization": f"Bearer {flask_app.provision_staff('race_reviewer')}"}
    client = app.test_client()
    first, second = submit(client), submit(client)
    draft = TriageDraft(request_id=second, summary="Pending", category="cooling",
                        priority="high", rationale="Fictional", support_option="Cooling")
    db.session.add(draft)
    db.session.commit()
    draft_id = draft.id
    flag = flag_for(client, headers, first, second)
    db.session.remove()
    request_thread = current_thread()
    merged = False

    def merge_before_write():
        nonlocal merged
        assert not merged
        merged = True
        # A separate request and database connection commits the merge while
        # the operation under test is between its initial read and write.
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(lambda: accept(app.test_client(), headers, flag, first)).result(timeout=10)
        assert response.status_code == 200

    def intercept_write(conn, cursor, statement, parameters, context, executemany):
        table = "support_request" if operation == "status" else "triage_draft"
        if current_thread() is request_thread and not merged and statement.startswith(f"UPDATE {table} SET"):
            merge_before_write()

    def generate(_):
        merge_before_write()
        return {"summary": "This draft must not be persisted"}

    if operation == "draft_generation":
        monkeypatch.setattr(import_module("app.controllers.llm_bp"), "generate_triage_draft", generate)
    event.listen(file_database, "before_cursor_execute", intercept_write)
    try:
        if operation == "status":
            response = client.patch(f"/api/requests/{second}", headers=headers, json={"status": "in progress"})
            expected = "Request is no longer active"
        elif operation == "draft_generation":
            response = client.post(f"/api/requests/{second}/triage", headers=headers)
            expected = "Use the active canonical request"
        else:
            path = f"/api/triage-drafts/{draft_id}"
            if operation == "draft_edit":
                response = client.patch(path, headers=headers, json={"priority": "critical", "revision": 0})
            else:
                action = "reject" if operation == "draft_close" else "approve"
                response = client.post(f"{path}/{action}", headers=headers, json={"revision": 0})
            expected = "Triage history for a merged original is read-only"
    finally:
        event.remove(file_database, "before_cursor_execute", intercept_write)
    assert merged
    assert response.status_code == 409
    assert response.json["error"] == expected
    source = db.session.get(SupportRequest, second)
    assert source.merged_into_id == first
    assert source.status == "new"
    assert source.first_started_at is None
    assert db.session.query(TriageDraft).filter_by(request_id=second).count() == 1
    assert db.session.get(TriageDraft, draft_id).status == "pending_review"


def test_legacy_sqlite_upgrade_rolls_back_and_preserves_records(file_database):
    with file_database.begin() as connection:
        connection.exec_driver_sql("""
            CREATE TABLE support_request (
                id INTEGER PRIMARY KEY, description VARCHAR(500), category VARCHAR(50),
                area VARCHAR(80), priority VARCHAR(20), status VARCHAR(20),
                created_at DATETIME, updated_at DATETIME, first_started_at VARCHAR(32)
            )
        """)
        connection.exec_driver_sql("""
            INSERT INTO support_request VALUES (7, 'Saved', 'cooling', 'Bolton', 'high',
                'in progress', '2025-01-01 10:00:00', '2025-01-01 11:00:00', '2025-01-01T11:00:00+00:00')
        """)
        connection.exec_driver_sql("""
            CREATE TABLE booking (
                id INTEGER PRIMARY KEY, request_id INTEGER, centre_id INTEGER,
                booking_date VARCHAR(20), booking_time VARCHAR(20), spaces_required INTEGER, status VARCHAR(20)
            )
        """)
        connection.exec_driver_sql(
            "INSERT INTO booking VALUES (2, 7, 1, '2030-07-01', '10:00', 2, 'confirmed')"
        )

    def fail_upgrade(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("ALTER TABLE booking ADD COLUMN cancellation_reason"):
            raise SQLAlchemyError("Forced migration failure")

    event.listen(file_database, "after_cursor_execute", fail_upgrade)
    try:
        with pytest.raises(SQLAlchemyError, match="Forced migration failure"):
            flask_app.init_db()
    finally:
        event.remove(file_database, "after_cursor_execute", fail_upgrade)
    assert inspect(file_database).get_table_names() == ["booking", "support_request"]
    assert "requester_name" not in {column["name"] for column in inspect(file_database).get_columns("support_request")}
    assert "cancellation_reason" not in {column["name"] for column in inspect(file_database).get_columns("booking")}
    flask_app.init_db()
    flask_app.init_db()
    legacy = db.session.get(SupportRequest, 7)
    assert (legacy.description, legacy.requester_name, legacy.merged_into_id) == ("Saved", None, None)
    assert legacy.first_started_at.isoformat() == "2025-01-01T11:00:00+00:00"
    booking = db.session.get(Booking, 2)
    assert (booking.request_id, booking.status, booking.spaces_required, booking.cancellation_reason) == (
        7, "confirmed", 2, None,
    )
    assert db.session.query(DuplicateFlag).count() == 0


@pytest.mark.parametrize("operation", ["generation", "edit", "approve", "reject", "abandon"])
def test_triage_winner_invalidates_merge_review_token(file_database, operation):
    flask_app.init_db()
    headers = {"Authorization": f"Bearer {flask_app.provision_staff('review_triage_winner')}"}
    client = app.test_client()
    first, second = submit(client), submit(client)
    draft = TriageDraft(request_id=second, summary="Pending", category="cooling", priority="high",
                        rationale="Fictional", support_option="Cooling",
                        reviewed_request_updated_at=db.session.get(SupportRequest, second).updated_at)
    db.session.add(draft)
    db.session.commit()
    path = f"/api/triage-drafts/{draft.id}"
    reviewed_flag = flag_for(client, headers, first, second)
    db.session.remove()
    merge_thread = current_thread()
    triage_won = False

    def complete_triage():
        with app.test_client() as worker:
            if operation == "generation":
                return worker.post(f"/api/requests/{second}/triage", headers=headers).status_code
            if operation == "edit":
                return worker.patch(path, headers=headers, json={"priority": "critical", "revision": 0}).status_code
            return worker.post(f"{path}/{operation}", headers=headers, json={"revision": 0}).status_code

    def before_merge(conn, cursor, statement, parameters, context, executemany):
        nonlocal triage_won
        if current_thread() is merge_thread and not triage_won and statement.startswith("UPDATE duplicate_flag SET"):
            triage_won = True
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(complete_triage).result(timeout=10) == 200

    event.listen(file_database, "before_cursor_execute", before_merge)
    try:
        stale = accept(client, headers, reviewed_flag, first)
    finally:
        event.remove(file_database, "before_cursor_execute", before_merge)
    assert triage_won
    assert stale.status_code == 409
    assert "Request details changed" in stale.json["error"]
    assert db.session.get(SupportRequest, second).merged_into_id is None
    refreshed_flag = flag_for(client, headers, first, second)
    assert refreshed_flag["review_token"] != reviewed_flag["review_token"]
    assert accept(client, headers, refreshed_flag, first).status_code == 200


def test_matching_handles_unicode_and_legacy_category_normalisation(client, staff_headers):
    first = submit(client, "Jose\u0301   Stra\u00dfe", area="Caf\u00e9   Town")
    db.session.get(SupportRequest, first).category = "  COOLING\t"
    db.session.commit()
    second = submit(client, "JOS\u00c9 STRASSE", area="CAFE\u0301 TOWN")
    assert flag_for(client, staff_headers, first, second)["matched_fields"] == ["requester_name", "area", "category"]


def test_triage_approval_reevaluates_new_category_match(client, staff_headers):
    first = submit(client)
    second = submit(client, category="welfare")
    assert client.get(QUEUE, headers=staff_headers).json == []
    draft = TriageDraft(request_id=second, summary="Cooling requested", category="cooling",
                        priority="high", rationale="Staff assessed the request", support_option="Cooling",
                        reviewed_request_updated_at=db.session.get(SupportRequest, second).updated_at)
    db.session.add(draft)
    db.session.commit()
    assert client.post(f"/api/triage-drafts/{draft.id}/approve", headers=staff_headers, json={"revision": 0}).status_code == 200
    assert flag_for(client, staff_headers, first, second)["decision"] == "pending"


def test_merge_rolls_back_before_audit_insertion(client, staff_headers, monkeypatch):
    controller = import_module("app.controllers.duplicates_bp")
    first, second = submit(client), submit(client)
    flag = flag_for(client, staff_headers, first, second)
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)

    def fail_before_insert(*args):
        body = db.session.get(SupportRequest, second)
        assert body.merged_into_id == first
        raise SQLAlchemyError("Forced failure before inserting audit")

    monkeypatch.setattr(controller, "_duplicate_audit", fail_before_insert)
    assert accept(client, staff_headers, flag, first).status_code == 500
    assert db.session.get(SupportRequest, first).original_at_merge is None
    assert db.session.get(SupportRequest, second).merged_into_id is None
    assert db.session.get(DuplicateFlag, flag["id"]).decision == "pending"
    assert db.session.query(AuditLog).filter_by(action="duplicate_accepted").count() == 0


def test_combined_legacy_migration_rolls_back_all_upgrade_groups(file_database):
    columns = {
        "support_request": ("first_started_at", "requester_name", "merged_into_id", "original_at_merge"),
        "booking": ("cancellation_reason",),
        "triage_draft": ("staff_assessment_edited", "decided_at", "decision_note"),
    }
    with file_database.begin() as conn:
        conn.exec_driver_sql("""
            CREATE TABLE support_request (
                id INTEGER PRIMARY KEY, description TEXT, category TEXT, area TEXT, priority TEXT,
                status TEXT, created_at TEXT, updated_at DATETIME
            )
        """)
        conn.exec_driver_sql("""
            CREATE TABLE booking (
                id INTEGER PRIMARY KEY, request_id INTEGER, centre_id INTEGER, booking_date TEXT,
                booking_time TEXT, spaces_required INTEGER, status TEXT
            )
        """)
        conn.exec_driver_sql("""
            CREATE TABLE triage_draft (
                id INTEGER PRIMARY KEY, request_id INTEGER, summary TEXT, category TEXT, priority TEXT,
                rationale TEXT, support_option TEXT, incomplete BOOLEAN, missing_fields_json TEXT,
                status TEXT, applied BOOLEAN, provider TEXT, mode TEXT, model TEXT, simulated BOOLEAN,
                is_live BOOLEAN, generation_path TEXT, created_at DATETIME, updated_at DATETIME
            )
        """)
        conn.exec_driver_sql("""
            INSERT INTO support_request VALUES
            (30, 'Preserved', 'cooling', 'Bolton', 'low', 'new', '2025-01-01 10:00:00', '2025-01-01 10:00:00')
        """)
        conn.exec_driver_sql("""
            INSERT INTO triage_draft (id, request_id, summary, status) VALUES (3, 30, 'Saved', 'pending_review')
        """)

    def fail_after_triage_upgrade(conn, cursor, statement, params, ctx, many):
        if statement.startswith("ALTER TABLE triage_draft ADD COLUMN decision_note"):
            raise SQLAlchemyError("US08c migration failure")

    event.listen(file_database, "after_cursor_execute", fail_after_triage_upgrade)
    try:
        with pytest.raises(SQLAlchemyError, match="US08c migration failure"):
            flask_app.init_db()
    finally:
        event.remove(file_database, "after_cursor_execute", fail_after_triage_upgrade)
    for table, names in columns.items():
        assert set(names).isdisjoint({column["name"] for column in inspect(file_database).get_columns(table)})
    flask_app.init_db()
    flask_app.init_db()
    for table, names in columns.items():
        assert set(names) <= {column["name"] for column in inspect(file_database).get_columns(table)}
    assert db.session.get(SupportRequest, 30).description == "Preserved"
    assert db.session.get(TriageDraft, 3).summary == "Saved"
