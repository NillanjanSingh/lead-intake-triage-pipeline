"""Turning a Lead row into the JSON shapes the API and webhook return."""
from app.db.models import Lead

EXTRACTED_KEYS = (
    "contact_name", "email", "company_name", "company_domain", "intent", "urgency",
    "budget", "summary", "confidence_score", "missing_fields",
)
ENRICHMENT_KEYS = (
    "domain_valid", "is_free_email", "website_live", "website_status_code", "website_title",
    "enrichment_errors",
)


def lead_response(lead: Lead, duplicate: bool = False) -> dict:
    """The task's response shape for POST /api/ingest."""
    extracted = lead.extracted or {}
    enrich = lead.enrichment or {}
    return {
        "lead_id": lead.id,
        "status": lead.status,
        "duplicate": duplicate,
        "extracted": {k: extracted.get(k) for k in EXTRACTED_KEYS} if lead.extracted else None,
        "enrichment": {k: enrich.get(k) for k in ENRICHMENT_KEYS} if lead.enrichment else None,
        "routing_reason": lead.routing_reason,
    }
