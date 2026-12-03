"""Outbound webhook: POST the structured lead JSON when a lead is AUTO_QUALIFIED or APPROVED.

Every attempt, successful or not, is stored in webhook_deliveries and echoed into the
lead's audit trace. Delivery never raises into the caller: a broken webhook must not
break ingestion. Failed deliveries are retried manually (POST /api/leads/{id}/webhook/retry).
"""
import logging
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Lead, Setting, WebhookDelivery
from app.services.pipeline_events import add_event
from app.services.serialize import lead_response
from app.services.ssrf import UnsafeURLError, assert_safe_url

log = logging.getLogger("webhook")

SETTING_KEY = "webhook_url"
TIMEOUT = 5.0
MAX_URL_CHARS = 2048
USER_AGENT = "LeadTriage-Webhook/1.0"

# Which lead statuses are delivered, and the event name sent with them.
DELIVERABLE = {"AUTO_QUALIFIED": "lead.auto_qualified", "APPROVED": "lead.approved"}


def mask_url(url: str) -> str:
    """Webhook URLs are secrets (Discord/Slack put the token in the path), and the
    dashboard is open to anyone, so only the host is ever stored in logs or shown."""
    host = urlsplit(url).hostname or "unknown-host"
    return f"https://{host}/…" if url.lower().startswith("https") else f"http://{host}/…"


async def get_webhook_url(session: AsyncSession) -> str | None:
    row = await session.get(Setting, SETTING_KEY)
    return row.value if row and row.value else None


async def set_webhook_url(session: AsyncSession, url: str | None) -> None:
    row = await session.get(Setting, SETTING_KEY)
    if row is None:
        session.add(Setting(key=SETTING_KEY, value=url))
    else:
        row.value = url
    await session.commit()


def build_payload(lead: Lead, event: str) -> dict:
    """Structured lead JSON. `text` (Slack) and `content` (Discord) carry a one-line
    summary so the same payload also works with those services' incoming webhooks."""
    data = lead_response(lead)
    ex = data["extracted"] or {}
    who = ex.get("contact_name") or ex.get("email") or "unknown contact"
    company = f" at {ex['company_name']}" if ex.get("company_name") else ""
    line = (f"[{lead.status}] {who}{company}: {ex.get('intent', '?')}, urgency {ex.get('urgency', '?')}. "
            f"{ex.get('summary', '')}")[:1800]
    return {
        "event": event,
        "text": line,
        "content": line,
        **data,
        "source": lead.source,
        "created_at": lead.created_at.isoformat() if lead.created_at else None,
        "sent_at": datetime.now(timezone.utc).isoformat(),
    }


async def deliver_lead(
    session: AsyncSession,
    lead: Lead,
    *,
    client: httpx.AsyncClient | None = None,
    resolver=None,
) -> WebhookDelivery | None:
    """Make one delivery attempt. Returns the logged attempt, or None if nothing was attempted
    (lead not deliverable, or no URL configured)."""
    event = DELIVERABLE.get(lead.status)
    if event is None:
        return None
    lead_id = lead.id
    url = await get_webhook_url(session)
    if not url:
        add_event(session, lead_id, "webhook_skipped", {"reason": "no webhook URL configured"})
        await session.commit()
        return None

    attempt = (await session.execute(
        select(func.count()).select_from(WebhookDelivery).where(WebhookDelivery.lead_id == lead_id)
    )).scalar() + 1
    payload = build_payload(lead, event)

    own_client = client is None
    client = client or httpx.AsyncClient(follow_redirects=False)  # never follow redirects with a POST
    status_code: int | None = None
    error: str | None = None
    try:
        await assert_safe_url(url, **({"resolver": resolver} if resolver else {}))  # no SSRF via settings
        resp = await client.post(url, json=payload, timeout=TIMEOUT, headers={"User-Agent": USER_AGENT})
        status_code = resp.status_code
        if 300 <= status_code < 400:
            error = f"HTTP {status_code}: redirects are not followed"
        elif not 200 <= status_code < 300:
            error = f"HTTP {status_code}: {resp.text[:200]}"
    except UnsafeURLError as e:
        error = f"blocked: {e}"
    except httpx.TimeoutException:
        error = f"timeout after {TIMEOUT:.0f}s"
    except httpx.HTTPError as e:
        error = f"network error: {type(e).__name__}"
    except Exception as e:  # delivery must never raise into the pipeline
        log.exception("Unexpected webhook failure for lead %s", lead_id)
        error = f"unexpected error: {type(e).__name__}"
    finally:
        if own_client:
            await client.aclose()

    masked = mask_url(url)
    delivery = WebhookDelivery(lead_id=lead_id, url=masked, status_code=status_code, error=error, attempt=attempt)
    session.add(delivery)
    add_event(session, lead_id, "webhook_delivery", {
        "attempt": attempt, "ok": error is None, "status_code": status_code, "error": error,
        "destination": masked, "event": event,
    })
    await session.commit()
    return delivery


async def notify_lead(session: AsyncSession, lead: Lead) -> None:
    """Pipeline hook for AUTO_QUALIFIED leads (approvals call deliver_lead directly)."""
    try:
        await deliver_lead(session, lead)
    except Exception:
        log.exception("Webhook notify failed for lead %s", lead.id)
        await session.rollback()
