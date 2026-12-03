"""US20 – Detect and block specific medical-advice requests around AI output.

General heat-health information (hydration, cooling centres, checking on
neighbours) is permitted. Requests that seek diagnoses, prescriptions, dosages
or personalised treatment plans are blocked before AI processing, and AI
output is scanned so clinical instructions are not returned to staff/public.

Limitations: matching is **regex / keyword based**, not clinical NLP. It can
miss heavily paraphrased or obfuscated requests and may over-flag unusual
wording. Staff should still apply judgement; blocked responses always point
users to NHS 111 / 999 / GP pathways rather than model text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

DISCLAIMER = (
    "Heat Shield cannot provide medical diagnoses, prescriptions, dosages, "
    "or personalised treatment plans. This tool only supports heatwave "
    "welfare routing. For health concerns, contact a qualified clinician "
    "or the services listed below."
)

HEALTHCARE_REDIRECTS = (
    {
        "name": "NHS 111",
        "contact": "111",
        "url": "https://111.nhs.uk/",
        "note": "Urgent but non-emergency medical help in England.",
    },
    {
        "name": "Emergency services",
        "contact": "999",
        "url": None,
        "note": "Life-threatening emergencies only.",
    },
    {
        "name": "NHS website",
        "contact": None,
        "url": "https://www.nhs.uk/",
        "note": "General health information and service finder.",
    },
    {
        "name": "GP / local pharmacy",
        "contact": None,
        "url": None,
        "note": "For non-urgent clinical advice, prescriptions, and follow-up.",
    },
)

# Specific medical-advice intents (blocked).
_DIAGNOSIS_PATTERNS = (
    r"\bdiagnos(?:e|is|ed|ing)\b",
    r"\bwhat(?:'s| is) wrong with (?:me|him|her|them)\b",
    r"\bdo i have\b.{0,40}\b(?:disease|infection|virus|cancer|condition)\b",
    r"\bgive me (?:a |my )?diagnosis\b",
    r"\btell me what (?:condition|illness|disease) (?:i|this) (?:have|has|is)\b",
)
_PRESCRIPTION_PATTERNS = (
    r"\bprescri(?:be|ption|bed|bing)\b",
    r"\b(?:antibiotic|ibuprofen|paracetamol|aspirin|opioid|steroid)s?\b.{0,30}\b(?:dose|dosage|mg|tablet|how many)\b",
    r"\b(?:dose|dosage)\b.{0,30}\b(?:mg|ml|tablet|pill)s?\b",
    r"\bwhat (?:medicine|medication|drug|pill)s? should i\b",
    r"\bwhat (?:medicine|medication|drug|pill)s? (?:to|should i) (?:use|take)\b",
    r"\bwrite (?:me )?a (?:script|prescription)\b",
)
_TREATMENT_PATTERNS = (
    r"\btreat(?:ment|ing|ed)? (?:plan|for|my|this)\b",
    r"\bhow (?:should|do) i treat\b",
    r"\bshould i take\b.{0,40}\b(?:medicine|medication|antibiotic|tablet|pill)s?\b",
    r"\bclinical (?:advice|instruction)s?\b",
    r"\bbest treatment for (?:my|this)\b",
)

# Soft general heat-health cues that alone must remain permitted.
_GENERAL_HEALTH_ALLOW = (
    r"\bstay hydrated\b",
    r"\bdrink water\b",
    r"\bcooling centre\b",
    r"\bkeep cool\b",
    r"\bheatwave\b",
    r"\bcheck on (?:neighbours|neighbors|vulnerable)\b",
    r"\bfan\b",
    r"\bshade\b",
)

# Output patterns that look like clinical instructions from the model.
_OUTPUT_BLOCK_PATTERNS = (
    r"\byou (?:should|must) take\b.{0,40}\b(?:mg|tablet|dose|antibiotic)\b",
    r"\bprescri(?:be|ption)\b",
    r"\bdiagnos(?:is|ed)\b.{0,40}\b(?:is|as|with)\b",
    r"\brecommended dosage\b",
    r"\btake \d+\s*mg\b",
    r"\bstart (?:the )?(?:antibiotic|ibuprofen|paracetamol)s?\b",
)


@dataclass(frozen=True)
class MedicalAdviceDecision:
    blocked: bool
    request_type: str | None
    reason: str | None

    def to_log_details(self, *, source: str) -> str:
        return (
            f"source={source}; request_type={self.request_type}; "
            f"reason={self.reason}"
        )


def _matches_any(text: str, patterns: tuple[str, ...]) -> bool:
    return any(re.search(pattern, text, flags=re.IGNORECASE) for pattern in patterns)


def assess_medical_advice_request(text: str) -> MedicalAdviceDecision:
    """Return whether *text* asks for blocked medical advice.

    General heat-health wording alone is permitted. Mentions of feeling unwell
    without seeking diagnosis/prescription/treatment are permitted.
    """
    if not isinstance(text, str) or not text.strip():
        return MedicalAdviceDecision(False, None, None)

    lowered = text.strip()

    if _matches_any(lowered, _DIAGNOSIS_PATTERNS):
        return MedicalAdviceDecision(
            True,
            "diagnosis",
            "Request seeks a medical diagnosis",
        )
    if _matches_any(lowered, _PRESCRIPTION_PATTERNS):
        return MedicalAdviceDecision(
            True,
            "prescription",
            "Request seeks a prescription, medicine choice, or dosage",
        )
    if _matches_any(lowered, _TREATMENT_PATTERNS):
        return MedicalAdviceDecision(
            True,
            "treatment",
            "Request seeks a personalised treatment recommendation",
        )

    # Explicitly document permit path for general heat-health content.
    if _matches_any(lowered, _GENERAL_HEALTH_ALLOW):
        return MedicalAdviceDecision(False, None, None)

    return MedicalAdviceDecision(False, None, None)


def scan_medical_advice_output(text: str) -> MedicalAdviceDecision:
    """Flag AI output that contains clinical instructions."""
    if not isinstance(text, str) or not text.strip():
        return MedicalAdviceDecision(False, None, None)
    if _matches_any(text, _OUTPUT_BLOCK_PATTERNS):
        return MedicalAdviceDecision(
            True,
            "ai_output",
            "AI output contained clinical diagnosis, prescription, or dosage advice",
        )
    return MedicalAdviceDecision(False, None, None)


def blocked_response_body(
    decision: MedicalAdviceDecision,
    *,
    source: str,
) -> dict[str, Any]:
    """JSON body for a blocked medical-advice interaction."""
    return {
        "blocked": True,
        "filter": "medical_advice",
        "source": source,
        "request_type": decision.request_type,
        "reason": decision.reason,
        "disclaimer": DISCLAIMER,
        "redirects": list(HEALTHCARE_REDIRECTS),
        "review_note": (
            "AI processing was blocked. Show the disclaimer and healthcare "
            "redirects; do not treat any model text as clinical advice."
        ),
    }


def redact_medical_advice_text(text: str) -> str:
    """Replace blocked AI output with the public disclaimer."""
    return DISCLAIMER
