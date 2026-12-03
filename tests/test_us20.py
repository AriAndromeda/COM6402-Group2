"""US20 – Medical advice filter around AI generate and triage."""

from app import SecurityAuditLog, db
from medical_advice_filter import (
    DISCLAIMER,
    assess_medical_advice_request,
    scan_medical_advice_output,
)


def _create_request(client, *, description, category="welfare"):
    resp = client.post(
        "/api/requests",
        json={
            "description": description,
            "category": category,
            "area": "Bolton",
        },
    )
    assert resp.status_code == 201
    return resp.get_json()["id"]


class TestMedicalAdviceDetection:
    def test_blocks_diagnosis_prescription_and_treatment_requests(self):
        cases = [
            ("Please diagnose what is wrong with me after the heat", "diagnosis"),
            ("Can you prescribe antibiotics for my infection?", "prescription"),
            ("What dosage of ibuprofen in mg should I take?", "prescription"),
            ("How should I treat this chest infection at home?", "treatment"),
            ("Should I take medication for this fever tonight?", "treatment"),
        ]
        for text, expected_type in cases:
            decision = assess_medical_advice_request(text)
            assert decision.blocked is True, text
            assert decision.request_type == expected_type, text
            assert decision.reason

    def test_permits_general_heat_health_information(self):
        permitted = [
            "Elderly neighbour needs a cooling centre during the heatwave",
            "Remind residents to stay hydrated and keep cool",
            "Practical help collecting water and a fan",
            "Feeling hot after walking — offer shade and water",
        ]
        for text in permitted:
            decision = assess_medical_advice_request(text)
            assert decision.blocked is False, text
            assert decision.request_type is None

    def test_output_scan_flags_clinical_instructions(self):
        flagged = scan_medical_advice_output(
            "You should take 500 mg antibiotics twice daily."
        )
        assert flagged.blocked is True
        assert flagged.request_type == "ai_output"
        clean = scan_medical_advice_output(
            "Stay hydrated and visit a cooling centre if needed."
        )
        assert clean.blocked is False


class TestLlmGenerateFilter:
    def test_blocks_medical_prompt_before_ai(
        self, client, staff_headers, monkeypatch
    ):
        called = {"generate": False}

        def fail_if_called(prompt):
            called["generate"] = True
            raise AssertionError("AI generate must not run for blocked prompts")

        monkeypatch.setattr(
            "app.get_adapter",
            lambda: type("A", (), {"generate": staticmethod(fail_if_called)})(),
        )

        resp = client.post(
            "/api/llm/generate",
            headers=staff_headers,
            json={
                "prompt": "Please diagnose my symptoms and prescribe antibiotics"
            },
        )
        assert resp.status_code == 422
        body = resp.get_json()
        assert body["blocked"] is True
        assert body["disclaimer"] == DISCLAIMER
        assert body["request_type"] in ("diagnosis", "prescription")
        assert any(item["name"] == "NHS 111" for item in body["redirects"])
        assert called["generate"] is False

        logs = db.session.scalars(
            db.select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == "MEDICAL_ADVICE_BLOCKED"
            )
        ).all()
        assert len(logs) >= 1
        assert "request_type=" in logs[-1].details
        assert "reason=" in logs[-1].details
        assert logs[-1].timestamp is not None

    def test_allows_general_heat_prompt(self, client, staff_headers):
        resp = client.post(
            "/api/llm/generate",
            headers=staff_headers,
            json={
                "prompt": (
                    "Fictional case: advise staff how to help a resident "
                    "stay hydrated in a heatwave."
                )
            },
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body.get("blocked") is not True
        assert "text" in body

    def test_redacts_unsafe_model_output(self, client, staff_headers, monkeypatch):
        class FakeAdapter:
            def generate(self, prompt):
                return {
                    "provider": "mock",
                    "mode": "mock",
                    "model": "mock",
                    "simulated": True,
                    "is_live": False,
                    "text": "You should take 250 mg antibiotics every 6 hours.",
                }

        monkeypatch.setattr("app.get_adapter", lambda: FakeAdapter())
        resp = client.post(
            "/api/llm/generate",
            headers=staff_headers,
            json={"prompt": "Fictional heatwave welfare case for staff notes"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["blocked"] is True
        assert body["text"] == DISCLAIMER
        assert body["redirects"]


class TestTriageFilter:
    def test_blocks_triage_when_description_seeks_medical_advice(
        self, client, staff_headers, monkeypatch
    ):
        request_id = _create_request(
            client,
            description=(
                "Please diagnose what is wrong with me and prescribe treatment"
            ),
            category="medical",
        )

        def fail_if_called(_data):
            raise AssertionError("triage generation must not run when blocked")

        monkeypatch.setattr("app.generate_triage_draft", fail_if_called)

        resp = client.post(
            f"/api/requests/{request_id}/triage",
            headers=staff_headers,
        )
        assert resp.status_code == 422
        body = resp.get_json()
        assert body["blocked"] is True
        assert body["request_id"] == request_id
        assert body["disclaimer"] == DISCLAIMER
        assert body["redirects"]
        assert "draft_id" not in body

        logs = db.session.scalars(
            db.select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == "MEDICAL_ADVICE_BLOCKED"
            )
        ).all()
        assert any("triage_input" in row.details for row in logs)

    def test_permits_triage_for_general_cooling_case(
        self, client, staff_headers
    ):
        request_id = _create_request(
            client,
            description=(
                "Elderly resident in Bolton needs a cool space during the heatwave"
            ),
            category="cooling",
        )
        resp = client.post(
            f"/api/requests/{request_id}/triage",
            headers=staff_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body.get("blocked") is not True
        assert body["draft_id"] is not None
