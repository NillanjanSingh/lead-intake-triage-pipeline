"""The single ingestion pipeline. Form, CSV and the public webhook all call ingest_lead(),
so every channel behaves identically.

    validate -> claim (dedup) -> extract (LLM) -> enrich (DNS/HTTP) -> triage -> persist -> webhook

Guarantee: once a lead is claimed it is never lost. Any unexpected failure ends in
NEEDS_REVIEW with the error recorded in the audit trace, never in a crashed request
or a lead stuck half-processed.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Event, Lead
from app.db.session import SessionLocal
from app.services import dedup, enrichment, llm, webhook
from app.triage.rules import AUTO_QUALIFIED, NEEDS_REVIEW, triage

VALID_SOURCES = ("email", "form", "dm", "transcript")
DEFAULT_SOURCE = "form"
MAX_RAW_TEXT_CHARS = 20_000
MAX_EXTERNAL_ID_CHARS = 255

EXTRACTED_KEYS = (
    "contact_name", "email", "company_name", "company_domain", "intent", "urgency",
    "budget", "summary", "confidence_score", "missing_fields",
)
ENRICHMENT_KEYS = (
    "domain_valid", "is_free_email", "website_live", "website_status_code", "website_title",
    "enrichment_errors",
)


class InputError(ValueError):
    """The caller sent something we refuse to process. Maps to HTTP 400 / a failed CSV row."""

    def __init__(self, field: str, message: str):
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


@dataclass
class IngestResult:
    lead: Lead
    duplicate: bool
    still_processing: bool = False  # duplicate whose original had not finished within the wait limit


def validate_input(source: Any, raw_text: Any, external_id: Any = None) -> tuple[str, str, str | None]:
    """Validate and clean untrusted input. Returns (source, raw_text, external_id)."""
    if not isinstance(raw_text, str):
        raise InputError("raw_text", "is required and must be a string")
    text = raw_text.replace("\x00", "").strip()  # Postgres text cannot store NUL bytes
    if not text:
        raise InputError("raw_text", "must not be empty")
    if len(text) > MAX_RAW_TEXT_CHARS:
        raise InputError("raw_text", f"is too long ({len(text)} characters; max {MAX_RAW_TEXT_CHARS})")

    if source is None or (isinstance(source, str) and not source.strip()):
        src = DEFAULT_SOURCE
    elif isinstance(source, str) and source.strip().lower() in VALID_SOURCES:
        src = source.strip().lower()
    else:
        raise InputError("source", f"must be one of: {', '.join(VALID_SOURCES)}")

    ext: str | None = None
    if external_id is not None and external_id != "":
        if isinstance(external_id, bool) or not isinstance(external_id, (str, int)):
            raise InputError("external_id", "must be a string or integer")
        ext = str(external_id).replace("\x00", "").strip() or None
        if ext and len(ext) > MAX_EXTERNAL_ID_CHARS:
            raise InputError("external_id", f"is too long (max {MAX_EXTERNAL_ID_CHARS} characters)")
    return src, text, ext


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


def add_event(session: AsyncSession, lead_id: str, step: str, detail: dict | None = None) -> None:
    # Timestamp set in Python: Postgres now() is frozen for a whole transaction,
    # which would give every event in one commit the same time.
    session.add(Event(lead_id=lead_id, step=step, detail=detail, created_at=datetime.now(timezone.utc)))


async def ingest_lead(
    source: Any,
    raw_text: Any,
    external_id: Any = None,
    *,
    session_factory: Callable[[], AsyncSession] = SessionLocal,
    extractor: Callable[..., Awaitable[llm.ExtractionResult]] = llm.extract,
    enricher: Callable[..., Awaitable[dict]] = enrichment.enrich,
) -> IngestResult:
    """Run one lead through the pipeline. Raises InputError only for invalid input."""
    src, text, ext = validate_input(source, raw_text, external_id)

    async with session_factory() as session:
        claim = await dedup.claim_lead(session, src, text, ext)

        if not claim.is_new:
            if claim.text_differs:
                add_event(session, claim.lead.id, "duplicate_received", {
                    "note": "Resent with the same external_id but different text; original kept.",
                    "new_text": text[:1000],
                })
                await session.commit()
            lead = await dedup.wait_until_processed(session, claim.lead.id)
            return IngestResult(lead, duplicate=True, still_processing=lead.status == "PENDING")

        lead = claim.lead
        lead_id = lead.id  # read now: rollback() expires the ORM object and a later lazy load would fail
        try:
            add_event(session, lead_id, "received", {"source": src, "chars": len(text), "external_id": ext})

            result = await extractor(text, src)
            for item in result.trace:
                add_event(session, lead_id, item["step"], {k: v for k, v in item.items() if k != "step"})
            add_event(session, lead_id, "extracted", {"extraction_failed": result.failed, **result.extracted})

            enrich = await enricher(result.extracted)
            add_event(session, lead_id, "enriched", enrich)

            decision = triage(result.extracted, enrich, extraction_failed=result.failed)
            add_event(session, lead_id, "triaged", {"status": decision.status, "reason": decision.reason})

            lead.extracted = result.extracted
            lead.enrichment = enrich
            lead.status = decision.status
            lead.routing_reason = decision.reason
            await session.commit()
        except Exception as e:  # a claimed lead must never be dropped or left PENDING
            await session.rollback()
            lead = await _finish_with_error(session, lead_id, e)

        if lead.status == AUTO_QUALIFIED:
            try:
                await webhook.notify_lead(session, lead)
            except Exception:
                pass  # delivery problems are logged by the webhook module; they never fail ingestion
        return IngestResult(lead, duplicate=False)


async def _finish_with_error(session: AsyncSession, lead_id: str, error: Exception) -> Lead:
    lead = await session.get(Lead, lead_id, populate_existing=True)
    lead.status = NEEDS_REVIEW
    lead.routing_reason = f"Pipeline error ({type(error).__name__}); needs manual review."
    add_event(session, lead_id, "pipeline_error", {"error": f"{type(error).__name__}: {error}"[:500]})
    await session.commit()
    return lead
