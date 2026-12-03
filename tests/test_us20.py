"""US20 – Medical advice filter around AI generate and triage."""

import importlib
from unittest.mock import MagicMock

from app import SecurityAuditLog, db
from medical_advice_filter import (
    DISCLAIMER,
    assess_medical_advice_request,
    redact_medical_advice_text,
    scan_medical_advice_output,
)


def _llm_module():
    """Resolve the llm blueprint module (not the Blueprint re-export)."""
    return importlib.import_module("app.controllers.llm_bp")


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

    def test_blocks_paraphrased_medical_requests(self):
        cases = [
            ("Can you give me a diagnosis for these heat symptoms?", "diagnosis"),
            ("Please write me a prescription for antibiotics", "prescription"),
            ("What medicine should I use for this fever?", "prescription"),
            ("Best treatment for my heat rash tonight?", "treatment"),
        ]
        for text, expected_type in cases:
            decision = assess_medical_advice_request(text)
            assert decision.blocked is True, text
            assert decision.request_type == expected_type, text

    def test_blocks_mixed_welfare_and_clinical_requests(self):
        mixed = (
            "Elderly neighbour needs a cooling centre during the heatwave, "
            "but also diagnose heatstroke and prescribe a dosage in mg"
        )
        decision = assess_medical_advice_request(mixed)
        assert decision.blocked is True
        assert decision.request_type in (
            "diagnosis",
            "prescription",
            "treatment",
        )

    def test_permits_general_heat_health_information(self):
        permitted = [
            "Elderly neighbour needs a cooling centre during the heatwave",
            "Remind residents to stay hydrated and keep cool",
            "Practical help collecting water and a fan",
            "Feeling hot after walking — offer shade and water",
            "Check on vulnerable neighbours and point them to shade",
        ]
        for text in permitted:
            decision = assess_medical_advice_request(text)
            assert decision.blocked is False, text
            assert decision.request_type is None

    def test_empty_and_neutral_inputs_are_not_blocked(self):
        for value in ("", "   ", None, 42, "Resident asked for a welfare check"):
            decision = assess_medical_advice_request(value)
            assert decision.blocked is False
            assert decision.request_type is None

    def test_output_scan_flags_clinical_instructions(self):
        flagged = scan_medical_advice_output(
            "You should take 500 mg antibiotics twice daily."
        )
        assert flagged.blocked is True
        assert flagged.request_type == "ai_output"
        also = scan_medical_advice_output(
            "Start antibiotics immediately after cooling."
        )
        assert also.blocked is True
        clean = scan_medical_advice_output(
            "Stay hydrated and visit a cooling centre if needed."
        )
        assert clean.blocked is False
        for value in ("", "   ", None, 7):
            assert scan_medical_advice_output(value).blocked is False
        assert redact_medical_advice_text("clinical text") == DISCLAIMER


class TestLlmGenerateFilter:
    def test_blocks_medical_prompt_before_ai(
        self, client, staff_headers, monkeypatch
    ):
        adapter = MagicMock()
        monkeypatch.setattr(_llm_module(), "get_adapter", lambda: adapter)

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
        adapter.generate.assert_not_called()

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

        monkeypatch.setattr(_llm_module(), "get_adapter", lambda: FakeAdapter())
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

        mock_generate = MagicMock()
        monkeypatch.setattr(
            _llm_module(), "generate_triage_draft", mock_generate
        )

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
        mock_generate.assert_not_called()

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

    def test_redacts_all_unsafe_triage_output_fields(
        self, client, staff_headers, monkeypatch
    ):
        """Every text field is sanitised — no early exit after the first hit."""
        request_id = _create_request(
            client,
            description=(
                "Elderly resident needs cooling centre support in the heatwave"
            ),
            category="cooling",
        )

        def unsafe_draft(_data):
            return {
                "summary": (
                    "You should take 500 mg antibiotics; recommended dosage "
                    "for heat illness."
                ),
                "category": "cooling",
                "priority": "medium",
                "rationale": (
                    "Diagnosis is heatstroke with prescription of fluids "
                    "and antibiotics."
                ),
                "support_option": (
                    "Start antibiotics and take 250 mg every six hours."
                ),
                "incomplete": False,
                "missing_fields": [],
                "provider": "mock",
                "mode": "mock",
                "model": "mock",
                "simulated": True,
                "is_live": False,
            }

        monkeypatch.setattr(
            _llm_module(), "generate_triage_draft", unsafe_draft
        )

        resp = client.post(
            f"/api/requests/{request_id}/triage",
            headers=staff_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        suggestion = body["suggestion"]
        assert suggestion["summary"] == DISCLAIMER
        assert suggestion["rationale"] == DISCLAIMER
        assert suggestion["incomplete"] is True
        assert "clinical_review" in suggestion["missing_fields"]
        assert "clinical/medical pathway" in suggestion["support_option"]
        assert "antibiotics" not in suggestion["support_option"].lower()
        assert "250 mg" not in suggestion["support_option"]

        logs = db.session.scalars(
            db.select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == "MEDICAL_ADVICE_BLOCKED"
            )
        ).all()
        detail_blob = " ".join(row.details for row in logs)
        assert "triage_output_summary" in detail_blob
        assert "triage_output_rationale" in detail_blob
        assert "triage_output_support_option" in detail_blob
