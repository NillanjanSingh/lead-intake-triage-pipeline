"""Deterministic triage. Pure function: no I/O, no LLM, easy to unit test.

The LLM only extracts fields; the final status is decided here.
"""
from dataclasses import dataclass

AUTO_QUALIFY_MIN_CONFIDENCE = 0.75
QUALIFYING_INTENTS = {"SALES", "PARTNERSHIP"}

AUTO_QUALIFIED = "AUTO_QUALIFIED"
NEEDS_REVIEW = "NEEDS_REVIEW"
REJECTED = "REJECTED"


@dataclass(frozen=True)
class TriageResult:
    status: str
    reason: str


def _confidence(extracted: dict) -> float:
    try:
        value = float(extracted.get("confidence_score") or 0)
    except (TypeError, ValueError):
        return 0.0
    return min(max(value, 0.0), 1.0)


def triage(
    extracted: dict | None,
    enrichment: dict | None,
    extraction_failed: bool = False,
) -> TriageResult:
    """Decide REJECTED / AUTO_QUALIFIED / NEEDS_REVIEW and explain why.

    extraction_failed is True when the LLM fallback produced the extracted
    data. The fallback's UNKNOWN intent says nothing about the lead itself, so
    it must go to a human, never be auto-rejected.
    """
    if extraction_failed or not extracted:
        return TriageResult(NEEDS_REVIEW, "Extraction failed or returned no data; needs manual review.")

    enrichment = enrichment or {}
    intent = str(extracted.get("intent") or "UNKNOWN").upper()
    confidence = _confidence(extracted)
    email = extracted.get("email")
    company = extracted.get("company_name")

    # --- REJECTED -----------------------------------------------------------
    if intent == "SPAM":
        return TriageResult(REJECTED, "Classified as spam.")
    if intent == "UNKNOWN" and not email and not company:
        return TriageResult(REJECTED, "No actionable business request and no way to follow up (no email or company).")

    # --- NEEDS_REVIEW (specific reasons, most important first) -----------------
    if intent not in QUALIFYING_INTENTS:
        if intent == "SUPPORT":
            return TriageResult(NEEDS_REVIEW, "Support request; route to a human.")
        return TriageResult(NEEDS_REVIEW, "Intent unclear; needs manual review.")
    if confidence < AUTO_QUALIFY_MIN_CONFIDENCE:
        return TriageResult(
            NEEDS_REVIEW,
            f"Confidence {confidence:.2f} is below the {AUTO_QUALIFY_MIN_CONFIDENCE} auto-qualify threshold.",
        )
    if not email:
        return TriageResult(NEEDS_REVIEW, "No contact email found in the message.")

    website_live = bool(enrichment.get("website_live"))
    is_free = bool(enrichment.get("is_free_email"))
    domain_valid = bool(enrichment.get("domain_valid"))

    # --- AUTO_QUALIFIED -------------------------------------------------------
    if domain_valid and not is_free:
        return TriageResult(
            AUTO_QUALIFIED,
            f"{intent} intent, confidence {confidence:.2f}, business email with valid domain.",
        )
    if website_live:
        return TriageResult(
            AUTO_QUALIFIED,
            f"{intent} intent, confidence {confidence:.2f}, company website is live.",
        )

    # --- remaining NEEDS_REVIEW cases -----------------------------------------
    if is_free:
        return TriageResult(NEEDS_REVIEW, "Free email provider and no live company website to verify.")
    return TriageResult(NEEDS_REVIEW, "Could not verify the email domain or company website.")
