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
        denied = client.patch(path, headers=staff_headers, json={"priority": "critical"})
    else:
        denied = client.post(f"{path}/{action}", headers=staff_headers)
    assert denied.status_code == 409
    assert client.get(path, headers=staff_headers).json == original
    assert client.get(f"/api/requests/{second}/triage/drafts", headers=staff_headers).json["drafts"] == [original]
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
