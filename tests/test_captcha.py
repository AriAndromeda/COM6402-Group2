"""CAPTCHA on public support-request creation."""

import base64
import hashlib
import hmac
import os
import time

import pytest

from app import CaptchaNonce, app as flask_app, db
from app.utils.captcha import (
    ISSUE_RATE_LIMIT,
    MAX_ANSWER_CHARS,
    check_issue_rate_limit,
    issue_captcha,
    verify_captcha,
)


def _nonce_count():
    return db.session.execute(db.text("SELECT COUNT(*) FROM captcha_nonce")).scalar()


def _solve_captcha(client):
    challenge = client.get("/api/captcha")
    assert challenge.status_code == 200
    body = challenge.get_json()
    token = body["captcha_token"]
    question = body["question"]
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


@pytest.fixture(autouse=True)
def _reset_captcha_extension_state(client):
    flask_app.extensions.pop("heatshield_captcha_issue_rate", None)
    flask_app.extensions.pop("heatshield_captcha_ephemeral_secret", None)
    yield
    flask_app.extensions.pop("heatshield_captcha_issue_rate", None)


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


def test_public_create_with_captcha_and_requester_name_us11(
    client, captcha_required, staff_headers
):
    token, answer = _solve_captcha(client)
    response = client.post(
        "/api/requests",
        json={
            "description": "Needs cooling support with requester name",
            "category": "cooling",
            "area": "Bolton",
            "requester_name": "Alex Example",
            "captcha_token": token,
            "captcha_answer": answer,
        },
    )
    assert response.status_code == 201
    assert "requester_name" not in response.get_json()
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
    assert _nonce_count() == 1


def test_expired_captcha_token_rejected_and_purged(client, captcha_required):
    challenge = issue_captcha(flask_app, ttl_seconds=60)
    token = challenge["captcha_token"]
    raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
    payload, _signature = raw.rsplit(":", 1)
    left, right, _expires, nonce = payload.split(":")
    expired_payload = f"{left}:{right}:{int(time.time()) - 10}:{nonce}"
    secret = flask_app.extensions["heatshield_captcha_ephemeral_secret"]
    expired_sig = hmac.new(
        secret.encode("utf-8"),
        expired_payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    expired_token = base64.urlsafe_b64encode(
        f"{expired_payload}:{expired_sig}".encode("utf-8")
    ).decode("ascii")

    # Seed an expired nonce row; verification should purge it.
    db.session.add(
        CaptchaNonce(nonce="old-expired-nonce", expires_at=int(time.time()) - 5)
    )
    db.session.commit()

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
    remaining = db.session.execute(
        db.text(
            "SELECT COUNT(*) FROM captcha_nonce WHERE nonce = 'old-expired-nonce'"
        )
    ).scalar()
    assert remaining == 0


@pytest.mark.parametrize(
    "answer",
    [
        None,
        True,
        False,
        [],
        {},
        1.5,
        "not-a-number",
        "1" * (MAX_ANSWER_CHARS + 1),
        " " * 5,
        "²",  # Unicode digit; isdigit() True but int() raises ValueError
        "١٢",  # Arabic-Indic digits — reject non-ASCII answers
        "4²",
    ],
)
def test_malformed_or_oversized_answers_return_400(
    client, captcha_required, answer
):
    token, _ignored = _solve_captcha(client)
    response = client.post(
        "/api/requests",
        json={
            "description": "Malformed captcha answer",
            "category": "welfare",
            "area": "Bolton",
            "captcha_token": token,
            "captcha_answer": answer,
        },
    )
    assert response.status_code == 400
    assert "captcha_answer" in response.get_json()["error"]


def test_unicode_digit_answer_does_not_500(client, captcha_required):
    """Regression: Unicode digits must 400, never raise into a 500."""
    token, _ignored = _solve_captcha(client)
    response = client.post(
        "/api/requests",
        json={
            "description": "Unicode digit captcha answer",
            "category": "welfare",
            "area": "Bolton",
            "captcha_token": token,
            "captcha_answer": "⁷",
        },
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == "captcha_answer is incorrect"


def test_oversized_token_rejected_safely(client, captcha_required):
    response = client.post(
        "/api/requests",
        json={
            "description": "Huge captcha token",
            "category": "welfare",
            "area": "Bolton",
            "captcha_token": "A" * 600,
            "captcha_answer": "1",
        },
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == "captcha_token is invalid"


def test_issue_rate_limit_blocks_burst(client):
    for _ in range(ISSUE_RATE_LIMIT):
        assert client.get("/api/captcha").status_code == 200
    limited = client.get("/api/captcha")
    assert limited.status_code == 429
    assert "Too many CAPTCHA requests" in limited.get_json()["error"]


def test_production_requires_captcha_secret(monkeypatch, client):
    monkeypatch.setenv("HEATSHIELD_ENV", "production")
    monkeypatch.delenv("HEATSHIELD_CAPTCHA_SECRET", raising=False)
    monkeypatch.delenv("HEATSHIELD_ALLOW_INSECURE_CAPTCHA", raising=False)
    flask_app.config["TESTING"] = False
    flask_app.extensions.pop("heatshield_captcha_ephemeral_secret", None)
    try:
        response = client.get("/api/captcha")
        assert response.status_code == 503
        assert "HEATSHIELD_CAPTCHA_SECRET" in response.get_json()["error"]
    finally:
        flask_app.config["TESTING"] = True


def test_verify_rejects_when_production_secret_missing(monkeypatch, client):
    monkeypatch.setenv("HEATSHIELD_ENV", "production")
    monkeypatch.delenv("HEATSHIELD_CAPTCHA_SECRET", raising=False)
    monkeypatch.delenv("HEATSHIELD_ALLOW_INSECURE_CAPTCHA", raising=False)
    flask_app.config["TESTING"] = False
    flask_app.extensions.pop("heatshield_captcha_ephemeral_secret", None)
    try:
        ok, error = verify_captcha(flask_app, "token", "1")
        assert ok is False
        assert "HEATSHIELD_CAPTCHA_SECRET" in error
    finally:
        flask_app.config["TESTING"] = True


def test_configured_secret_is_used(monkeypatch, client, captcha_required):
    monkeypatch.setenv("HEATSHIELD_CAPTCHA_SECRET", "unit-test-captcha-secret")
    flask_app.extensions.pop("heatshield_captcha_ephemeral_secret", None)
    token, answer = _solve_captcha(client)
    raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
    payload, signature = raw.rsplit(":", 1)
    expected = hmac.new(
        b"unit-test-captcha-secret",
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert hmac.compare_digest(signature, expected)

    response = client.post(
        "/api/requests",
        json={
            "description": "Signed with configured secret",
            "category": "welfare",
            "area": "Bolton",
            "captcha_token": token,
            "captcha_answer": answer,
        },
    )
    assert response.status_code == 201


def test_check_issue_rate_limit_helper_directly(client):
    for _ in range(ISSUE_RATE_LIMIT):
        ok, _error = check_issue_rate_limit(flask_app, "203.0.113.10")
        assert ok is True
    ok, error = check_issue_rate_limit(flask_app, "203.0.113.10")
    assert ok is False
    assert "Too many" in error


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


def test_allow_insecure_captcha_flag_permits_ephemeral_secret(monkeypatch, client):
    monkeypatch.setenv("HEATSHIELD_ENV", "production")
    monkeypatch.setenv("HEATSHIELD_ALLOW_INSECURE_CAPTCHA", "true")
    monkeypatch.delenv("HEATSHIELD_CAPTCHA_SECRET", raising=False)
    flask_app.config["TESTING"] = False
    flask_app.extensions.pop("heatshield_captcha_ephemeral_secret", None)
    try:
        response = client.get("/api/captcha")
        assert response.status_code == 200
        assert response.get_json()["captcha_token"]
    finally:
        flask_app.config["TESTING"] = True


def test_parse_token_rejects_malformed_payloads(client):
    from app.utils import captcha as captcha_utils

    assert captcha_utils._parse_token(flask_app, "") is None
    assert captcha_utils._parse_token(flask_app, "!!!not-base64!!!") is None

    # Valid base64 but missing signature separator after decode.
    bare = base64.urlsafe_b64encode(b"no-signature-here").decode("ascii")
    assert captcha_utils._parse_token(flask_app, bare) is None

    challenge = issue_captcha(flask_app)
    token = challenge["captcha_token"]
    raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
    payload, _sig = raw.rsplit(":", 1)

    bad_sig = base64.urlsafe_b64encode(f"{payload}:deadbeef".encode("utf-8")).decode(
        "ascii"
    )
    assert captcha_utils._parse_token(flask_app, bad_sig) is None

    secret = flask_app.extensions["heatshield_captcha_ephemeral_secret"]

    def _signed(payload_text: str) -> str:
        signature = hmac.new(
            secret.encode("utf-8"),
            payload_text.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return base64.urlsafe_b64encode(
            f"{payload_text}:{signature}".encode("utf-8")
        ).decode("ascii")

    assert captcha_utils._parse_token(
        flask_app, _signed(f"x:y:{int(time.time()) + 60}:abcd1234")
    ) is None
    assert captcha_utils._parse_token(
        flask_app, _signed(f"1:2:{int(time.time()) + 60}:{'n' * 65}")
    ) is None
    assert captcha_utils._parse_token(
        flask_app, _signed(f"1:2:{int(time.time()) + 60}:")
    ) is None
    assert captcha_utils._parse_token(
        flask_app, _signed(f"1:2:{int(time.time()) + 60}")
    ) is None


def test_captcha_required_env_overrides(monkeypatch, client):
    from app.utils.captcha import captcha_is_required

    flask_app.config.pop("CAPTCHA_REQUIRED", None)
    monkeypatch.setenv("HEATSHIELD_CAPTCHA_REQUIRED", "true")
    assert captcha_is_required(flask_app) is True
    monkeypatch.setenv("HEATSHIELD_CAPTCHA_REQUIRED", "false")
    assert captcha_is_required(flask_app) is False


def test_verify_rejects_non_string_token(client):
    ok, error = verify_captcha(flask_app, 12345, "1")
    assert ok is False
    assert error == "captcha_token is invalid"


def test_issue_captcha_raises_when_secret_unavailable(monkeypatch, client):
    monkeypatch.setenv("HEATSHIELD_ENV", "production")
    monkeypatch.delenv("HEATSHIELD_CAPTCHA_SECRET", raising=False)
    monkeypatch.delenv("HEATSHIELD_ALLOW_INSECURE_CAPTCHA", raising=False)
    flask_app.config["TESTING"] = False
    flask_app.extensions.pop("heatshield_captcha_ephemeral_secret", None)
    try:
        with pytest.raises(RuntimeError, match="HEATSHIELD_CAPTCHA_SECRET"):
            issue_captcha(flask_app)
    finally:
        flask_app.config["TESTING"] = True
