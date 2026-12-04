import pytest


@pytest.mark.parametrize("action", ["generate", "edit", "approve", "reject", "abandon"])
def test_retired_original_keeps_readable_triage_but_rejects_writes(client, staff_headers, action):
    payload = {"category": "cooling", "area": "Bolton", "requester_name": "Fictional Reviewer",
               "description": "Needs accessible cooling and transport support"}
    first = client.post("/api/requests", json=payload).json["id"]
    second = client.post("/api/requests", json=payload | {"description": "Need a quiet accessible cooling area"}).json["id"]
    generated = client.post(f"/api/requests/{second}/triage", headers=staff_headers)
    assert generated.status_code == 200
    path = f"/api/triage-drafts/{generated.json['draft_id']}"
    queue = client.get("/api/duplicate-flags", headers=staff_headers)
    assert queue.status_code == 200
    flag, = queue.json
    accepted = client.post(f"/api/duplicate-flags/{flag['id']}/accept", headers=staff_headers,
                           json={"canonical_id": first, "review_token": flag["review_token"]})
    assert accepted.status_code == 200
    original = client.get(path, headers=staff_headers).json
    if action == "generate":
        denied = client.post(f"/api/requests/{second}/triage", headers=staff_headers)
    elif action == "edit":
        denied = client.patch(path, headers=staff_headers, json={"priority": "critical", "revision": 0})
    else:
        denied = client.post(f"{path}/{action}", headers=staff_headers, json={"revision": 0})
    assert denied.status_code == 409
    assert client.get(path, headers=staff_headers).json == original
    listing = client.get(f"/api/requests/{second}/triage/drafts", headers=staff_headers)
    assert listing.status_code == 200
    [listed] = listing.json["drafts"]
    assert listed == original | {"request_review_current": True}
    assert [row["id"] for row in client.get("/api/requests", headers=staff_headers).json] == [first]


@pytest.mark.parametrize("shape", ["self", "cycle", "indirect"])
def test_duplicate_history_rejects_corrupt_canonical_links(client, staff_headers, shape):
    from app import SupportRequest, db

    rows = [SupportRequest(area="Bolton", category="cooling", description=f"Fictional request {i}")
            for i in range(3)]
    db.session.add_all(rows)
    db.session.flush()
    first, second, third = rows
    links = {"self": (first, first), "cycle": (second, first), "indirect": (second, third)}
    first_destination, second_destination = links[shape]
    first.merged_into_id = first_destination.id
    second.merged_into_id = second_destination.id
    db.session.commit()

    result = client.get(f"/api/requests/{first.id}/duplicate-history", headers=staff_headers)
    assert result.status_code == 409
    assert "requests" not in result.json


def test_medical_filter_and_retired_request_guard_do_not_generate_drafts(client, staff_headers, monkeypatch):
    from importlib import import_module
    from unittest.mock import Mock

    from app import SecurityAuditLog, TriageDraft, db
    from test_us11 import accept, flag_for, submit

    controller = import_module("app.controllers.llm_bp")
    generate = Mock(side_effect=AssertionError("AI must not run"))
    monkeypatch.setattr(controller, "generate_triage_draft", generate)
    canonical = submit(client, category="medical", description="Fictional welfare check")
    source = submit(client, category="medical", description="Please diagnose my symptoms and prescribe treatment")
    route = f"/api/requests/{source}/triage"

    assert client.post(route).status_code == 401
    active = client.post(route, headers=staff_headers)
    assert active.status_code == 422 and active.json["blocked"] is True
    assert active.json["redirects"]
    flagged = db.session.query(SecurityAuditLog).filter_by(event_type="MEDICAL_ADVICE_BLOCKED")
    count = flagged.count()
    assert count == 1

    assert accept(client, staff_headers, flag_for(client, staff_headers, canonical, source), canonical).status_code == 200
    retired = client.post(route, headers=staff_headers)
    assert retired.status_code == 409
    assert "canonical request" in retired.json["error"]
    assert flagged.count() == count
    assert db.session.query(TriageDraft).filter_by(request_id=source).count() == 0
    generate.assert_not_called()


def test_free_text_search_omits_retired_original_by_description_and_id(client, staff_headers):
    from test_us11 import accept, flag_for, submit

    canonical = submit(client, description="Accessible cooling at the fictional Fern Hall")
    source = submit(client, description="Accessible cooling arrangements near the fictional Willow Gate")

    def search(text):
        result = client.get("/api/requests", headers=staff_headers, query_string={"q":text, "category":"cooling"})
        assert result.status_code == 200
        return [entry["id"] for entry in result.json]

    assert client.get("/api/requests", query_string={"q":"Willow Gate"}).status_code == 401
    assert search("  WILLOW GATE ") == [source]
    assert search(str(source)) == [source]
    assert accept(client, staff_headers, flag_for(client, staff_headers, canonical, source), canonical).status_code == 200
    assert search("WILLOW GATE") == []
    assert search(str(source)) == []
    assert search("accessible cooling") == [canonical]
    history = client.get(f"/api/requests/{source}/duplicate-history", headers=staff_headers)
    assert history.status_code == 200
    assert history.json["canonical_id"] == canonical
    assert "Willow Gate" in history.json["requests"][1]["description"]
