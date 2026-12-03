"""Lead routes: list/filter, detail + trace, approve (with edits), reject, CSV export, webhook retry."""
import csv
import io
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.common import error
from app.db.models import Lead
from app.db.session import get_session
from app.models.schemas import NULLABLE_FIELDS, Extracted
from app.services import enrichment, llm, webhook
from app.services.pipeline_events import add_event
from app.services.serialize import lead_response

router = APIRouter()

FILTERABLE = ("AUTO_QUALIFIED", "NEEDS_REVIEW", "APPROVED", "REJECTED", "PENDING")
EDITABLE = ("contact_name", "email", "company_name", "company_domain", "intent", "urgency", "budget",
            "summary", "confidence_score")
MAX_LIST = 500
MAX_EXPORT = 5000


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def parse_status(value: str | None) -> str | None:
    """None means 'All'. Raises ValueError for unknown values."""
    if value is None or value.strip() == "" or value.strip().upper() == "ALL":
        return None
    v = value.strip().upper().replace("-", "_").replace(" ", "_")
    if v not in FILTERABLE:
        raise ValueError(f"status must be ALL or one of: {', '.join(FILTERABLE)}")
    return v


def lead_summary(lead: Lead) -> dict:
    ex = lead.extracted or {}
    return {
        "lead_id": lead.id,
        "created_at": iso(lead.created_at),
        "source": lead.source,
        "status": lead.status,
        "contact_name": ex.get("contact_name"),
        "email": ex.get("email"),
        "company_name": ex.get("company_name"),
        "intent": ex.get("intent"),
        "urgency": ex.get("urgency"),
        "confidence_score": ex.get("confidence_score"),
        "routing_reason": lead.routing_reason,
        "preview": lead.raw_text[:140],
    }


def lead_detail(lead: Lead) -> dict:
    return {
        **lead_response(lead),
        "source": lead.source,
        "external_id": lead.external_id,
        "raw_text": lead.raw_text,
        "created_at": iso(lead.created_at),
        "updated_at": iso(lead.updated_at),
        "events": [{"step": e.step, "detail": e.detail, "created_at": iso(e.created_at)} for e in lead.events],
        "webhook_deliveries": [
            {"attempt": d.attempt, "status_code": d.status_code, "error": d.error, "destination": d.url,
             "ok": d.error is None, "created_at": iso(d.created_at)}
            for d in lead.deliveries
        ],
    }


async def load_lead(session: AsyncSession, lead_id: str) -> Lead | None:
    result = await session.execute(
        select(Lead).options(selectinload(Lead.events), selectinload(Lead.deliveries))
        .where(Lead.id == lead_id).execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


def csv_safe(value) -> str:
    """Neutralise spreadsheet formula injection: a lead's text is attacker-controlled, and
    Excel/Sheets execute cells starting with = + - @ (or tab/CR) when the export is opened."""
    if value is None:
        return ""
    s = str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


EXPORT_COLUMNS = [
    "lead_id", "created_at", "source", "status", "contact_name", "email", "company_name", "company_domain",
    "intent", "urgency", "budget", "confidence_score", "summary", "missing_fields", "routing_reason",
    "domain_valid", "is_free_email", "website_live", "website_status_code", "website_title", "raw_text",
]


def export_csv(leads: list[Lead]) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(EXPORT_COLUMNS)
    for lead in leads:
        ex, en = lead.extracted or {}, lead.enrichment or {}
        row = {
            "lead_id": lead.id, "created_at": iso(lead.created_at), "source": lead.source, "status": lead.status,
            "missing_fields": "; ".join(ex.get("missing_fields") or []), "routing_reason": lead.routing_reason,
            "raw_text": lead.raw_text, **{k: ex.get(k) for k in (
                "contact_name", "email", "company_name", "company_domain", "intent", "urgency", "budget",
                "confidence_score", "summary")},
            **{k: en.get(k) for k in ("domain_valid", "is_free_email", "website_live", "website_status_code", "website_title")},
        }
        writer.writerow([csv_safe(row[c]) for c in EXPORT_COLUMNS])
    return "﻿" + out.getvalue()  # BOM so Excel opens it as UTF-8


async def select_leads(session: AsyncSession, status: str | None, limit: int, offset: int = 0) -> list[Lead]:
    q = select(Lead).order_by(Lead.created_at.desc(), Lead.id)
    if status:
        q = q.where(Lead.status == status)
    return list((await session.execute(q.limit(limit).offset(offset))).scalars())


def read_int(params, name: str, default: int, lo: int, hi: int) -> int:
    raw = params.get(name)
    if raw is None:
        return default
    try:
        return min(max(int(raw), lo), hi)
    except ValueError:
        raise ValueError(f"{name} must be an integer")


# --- list / export / detail ---------------------------------------------------------------

@router.get("/api/leads")
async def list_leads(request: Request, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    try:
        status = parse_status(request.query_params.get("status"))
        limit = read_int(request.query_params, "limit", 100, 1, MAX_LIST)
        offset = read_int(request.query_params, "offset", 0, 0, 10**9)
    except ValueError as e:
        return error(400, "invalid_query", str(e))
    leads = await select_leads(session, status, limit, offset)
    counts = dict((await session.execute(select(Lead.status, func.count()).group_by(Lead.status))).all())
    return JSONResponse({
        "leads": [lead_summary(lead) for lead in leads],
        "counts": {"ALL": sum(counts.values()), **{s: counts.get(s, 0) for s in FILTERABLE}},
        "filter": status or "ALL",
    })


@router.get("/api/leads/export.csv")  # declared before /{lead_id} so it is not captured by it
async def export_leads(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    try:
        status = parse_status(request.query_params.get("status"))
    except ValueError as e:
        return error(400, "invalid_query", str(e))
    leads = await select_leads(session, status, MAX_EXPORT)
    name = f"leads-{(status or 'all').lower()}-{datetime.now(timezone.utc):%Y%m%d}.csv"
    return Response(export_csv(leads), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/api/leads/{lead_id}")
async def get_lead(lead_id: str, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    lead = await load_lead(session, lead_id)
    if lead is None:
        return error(404, "not_found", f"No lead with id {lead_id}.")
    return JSONResponse(lead_detail(lead))


# --- review actions ---------------------------------------------------------------------------

async def read_optional_json(request: Request) -> dict | JSONResponse:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        payload = await request.json()
    except ValueError:
        return error(400, "invalid_json", "Request body must be valid JSON.")
    if not isinstance(payload, dict):
        return error(400, "invalid_body", "Request body must be a JSON object.")
    return payload


def apply_edits(current: dict | None, edits: dict) -> tuple[dict, dict]:
    """Merge reviewer edits into the extracted data. Returns (new_extracted, diff).
    Raises ValueError(field, message) on invalid input."""
    unknown = [k for k in edits if k not in EDITABLE]
    if unknown:
        raise ValueError(f"{unknown[0]}|is not an editable field (editable: {', '.join(EDITABLE)})")
    merged = {**(current or llm.fallback_extraction("manual review")), **edits}
    email = merged.get("email")
    if isinstance(email, str) and email.strip() and not enrichment.email_domain(email):
        raise ValueError("email|is not a valid email address")
    if isinstance(merged.get("company_domain"), str) and merged["company_domain"].strip():
        host = enrichment.normalize_domain(merged["company_domain"])
        if not host:
            raise ValueError("company_domain|is not a valid hostname")
        merged["company_domain"] = host
    try:
        clean = Extracted.model_validate({**merged, "missing_fields": []}).model_dump()
    except ValidationError as e:
        first = e.errors()[0]
        raise ValueError(f"{'.'.join(str(p) for p in first['loc'])}|{first['msg']}")
    clean["missing_fields"] = [f for f in NULLABLE_FIELDS if not clean.get(f)]
    before = current or {}
    diff = {k: {"from": before.get(k), "to": clean[k]} for k in EDITABLE if before.get(k) != clean[k]}
    return clean, diff


async def transition(session: AsyncSession, lead_id: str, new_status: str, **values) -> bool:
    """Atomically move NEEDS_REVIEW -> new_status. Returns False if someone else got there first
    (double click, two reviewers), which is what prevents a second webhook delivery."""
    result = await session.execute(
        update(Lead).where(Lead.id == lead_id, Lead.status == "NEEDS_REVIEW")
        .values(status=new_status, **values).returning(Lead.id)
    )
    return result.first() is not None


@router.post("/api/leads/{lead_id}/approve")
async def approve_lead(lead_id: str, request: Request, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    payload = await read_optional_json(request)
    if isinstance(payload, JSONResponse):
        return payload
    edits = payload.get("edits") or {}
    if not isinstance(edits, dict):
        return error(400, "invalid_input", '"edits" must be an object of field values.', "edits")

    lead = await load_lead(session, lead_id)
    if lead is None:
        return error(404, "not_found", f"No lead with id {lead_id}.")
    if lead.status != "NEEDS_REVIEW":
        return error(409, "not_reviewable", f"Only NEEDS_REVIEW leads can be approved (this one is {lead.status}).")

    try:
        extracted, diff = apply_edits(lead.extracted, edits)
    except ValueError as e:
        field, _, msg = str(e).partition("|")
        return error(400, "invalid_input", f"{field} {msg}", field)

    # An edited email or domain makes the old enrichment stale: look it up again (live).
    new_enrichment, enrich_error = lead.enrichment, None
    if diff.keys() & {"email", "company_domain"}:
        try:
            new_enrichment = await enrichment.enrich(extracted)
        except Exception as e:  # enrich() should not raise, but approval must not depend on it
            enrich_error = f"{type(e).__name__}: {e}"

    previous_reason = lead.routing_reason
    if not await transition(session, lead_id, "APPROVED", extracted=extracted, enrichment=new_enrichment,
                            routing_reason="Approved by reviewer."):
        await session.rollback()
        return error(409, "not_reviewable", "This lead was already handled by someone else.")
    if diff:
        add_event(session, lead_id, "edited", {"changes": diff, "re_enriched": new_enrichment is not lead.enrichment,
                                               "enrichment_error": enrich_error})
    add_event(session, lead_id, "approved", {"by": "reviewer", "previous_reason": previous_reason})
    await session.commit()

    lead = await load_lead(session, lead_id)
    delivery = None
    try:
        delivery = await webhook.deliver_lead(session, lead)
    except Exception:  # approval stands even if delivery blew up; the retry button is there
        await session.rollback()
    lead = await load_lead(session, lead_id)
    return JSONResponse({
        "lead": lead_detail(lead),
        "webhook": {
            "attempted": delivery is not None,
            "delivered": bool(delivery and delivery.error is None),
            "status_code": delivery.status_code if delivery else None,
            "error": delivery.error if delivery else "no webhook URL configured",
        },
    })


@router.post("/api/leads/{lead_id}/reject")
async def reject_lead(lead_id: str, request: Request, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    payload = await read_optional_json(request)
    if isinstance(payload, JSONResponse):
        return payload
    reason = payload.get("reason")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 500):
        return error(400, "invalid_input", "reason must be a string of at most 500 characters.", "reason")

    lead = await load_lead(session, lead_id)
    if lead is None:
        return error(404, "not_found", f"No lead with id {lead_id}.")
    if lead.status != "NEEDS_REVIEW":
        return error(409, "not_reviewable", f"Only NEEDS_REVIEW leads can be rejected (this one is {lead.status}).")

    text = "Rejected by reviewer." + (f" {reason.strip()}" if reason and reason.strip() else "")
    previous_reason = lead.routing_reason
    if not await transition(session, lead_id, "REJECTED", routing_reason=text):
        await session.rollback()
        return error(409, "not_reviewable", "This lead was already handled by someone else.")
    add_event(session, lead_id, "rejected", {"by": "reviewer", "reason": reason, "previous_reason": previous_reason})
    await session.commit()
    return JSONResponse({"lead": lead_detail(await load_lead(session, lead_id))})


# --- webhook retry ------------------------------------------------------------------------------

@router.post("/api/leads/{lead_id}/webhook/retry")
async def retry_webhook(lead_id: str, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    lead = await session.get(Lead, lead_id)
    if lead is None:
        return error(404, "not_found", f"No lead with id {lead_id}.")
    if lead.status not in webhook.DELIVERABLE:
        return error(409, "not_deliverable", f"Only AUTO_QUALIFIED or APPROVED leads are delivered (this one is {lead.status}).")
    if not await webhook.get_webhook_url(session):
        return error(409, "no_webhook_configured", "Set a webhook URL in settings first.")

    delivery = await webhook.deliver_lead(session, lead)
    return JSONResponse({
        "lead_id": lead_id,
        "delivered": delivery.error is None,
        "attempt": delivery.attempt,
        "status_code": delivery.status_code,
        "error": delivery.error,
    })
