"""CAPTCHA on public support-request creation."""

import base64
import hashlib
import hmac
import time

import pytest

from app import app as flask_app
from app.utils.captcha import issue_captcha


def _solve_captcha(client):
    challenge = client.get("/api/captcha")
    assert challenge.status_code == 200
    body = challenge.get_json()
    token = body["captcha_token"]
    question = body["question"]
    # "What is X + Y?"
    parts = question.removeprefix("What is ").removesuffix("?").split(" + ")
    assert len(parts) == 2
    answer = int(parts[0]) + int(parts[1])
    return token, answer


@pytest.fixture
def captcha_required(client):
    """Force captcha checks even under the Flask TESTING flag."""
    flask_app.config["CAPTCHA_REQUIRED"] = True
    yield
    flask_app.config.pop("CAPTCHA_REQUIRED", None)


def test_get_captcha_returns_question_and_token(client):
    response = client.get("/api/captcha")
    assert response.status_code == 200
    body = response.get_json()
    assert isinstance(body["captcha_token"], str) and body["captcha_token"]
    assert body["question"].startswith("What is ")
    assert isinstance(body["expires_in"], int)
    assert body["expires_in"] > 0


def test_public_create_requires_captcha_when_enforced(client, captcha_required, staff_headers):
    response = client.post(
        "/api/requests",
        json={
            "description": "Needs cooling support",
            "category": "cooling",
            "area": "Bolton",
        },
    )
    assert response.status_code == 400
    assert "captcha" in response.get_json()["error"]

    listed = client.get("/api/requests", headers=staff_headers)
    assert listed.status_code == 200
    assert listed.get_json() == []


def test_public_create_accepts_valid_captcha(client, captcha_required, staff_headers):
    token, answer = _solve_captcha(client)
    response = client.post(
        "/api/requests",
        json={
            "description": "Needs cooling support",
            "category": "cooling",
            "area": "Bolton",
            "captcha_token": token,
            "captcha_answer": answer,
        },
    )
    assert response.status_code == 201
    assert response.get_json()["area"] == "Bolton"

    listed = client.get("/api/requests", headers=staff_headers)
    assert len(listed.get_json()) == 1


def test_wrong_captcha_answer_rejected(client, captcha_required, staff_headers):
    token, answer = _solve_captcha(client)
    response = client.post(
        "/api/requests",
        json={
            "description": "Needs cooling support",
            "category": "cooling",
            "area": "Bolton",
            "captcha_token": token,
            "captcha_answer": answer + 1,
        },
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == "captcha_answer is incorrect"

    listed = client.get("/api/requests", headers=staff_headers)
    assert listed.get_json() == []


def test_captcha_token_cannot_be_reused(client, captcha_required):
    token, answer = _solve_captcha(client)
    first = client.post(
        "/api/requests",
        json={
            "description": "First submission",
            "category": "welfare",
            "area": "Bolton",
            "captcha_token": token,
            "captcha_answer": answer,
        },
    )
    assert first.status_code == 201

    second = client.post(
        "/api/requests",
        json={
            "description": "Replay submission",
            "category": "welfare",
            "area": "Bolton",
            "captcha_token": token,
            "captcha_answer": answer,
        },
    )
    assert second.status_code == 400
    assert second.get_json()["error"] == "captcha_token has already been used"


def test_expired_captcha_token_rejected(client, captcha_required, monkeypatch):
    challenge = issue_captcha(ttl_seconds=60)
    token = challenge["captcha_token"]
    raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
    payload, signature = raw.rsplit(":", 1)
    left, right, _expires, nonce = payload.split(":")
    expired_payload = f"{left}:{right}:{int(time.time()) - 10}:{nonce}"
    secret = "heatshield-dev-captcha-secret"
    expired_sig = hmac.new(
        secret.encode("utf-8"),
        expired_payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    expired_token = base64.urlsafe_b64encode(
        f"{expired_payload}:{expired_sig}".encode("utf-8")
    ).decode("ascii")

    response = client.post(
        "/api/requests",
        json={
            "description": "Expired captcha attempt",
            "category": "welfare",
            "area": "Bolton",
            "captcha_token": expired_token,
            "captcha_answer": int(left) + int(right),
        },
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == "captcha_token has expired"


def test_testing_mode_allows_omitted_captcha_by_default(client, staff_headers):
    """Existing unit suites keep working when CAPTCHA_REQUIRED is unset."""
    assert flask_app.config.get("TESTING") is True
    flask_app.config.pop("CAPTCHA_REQUIRED", None)

    response = client.post(
        "/api/requests",
        json={
            "description": "Legacy test path without captcha fields",
            "category": "welfare",
            "area": "Horwich",
        },
    )
    assert response.status_code == 201
    listed = client.get("/api/requests", headers=staff_headers)
    assert len(listed.get_json()) == 1
