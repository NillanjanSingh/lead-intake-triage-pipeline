"""Lead routes. B2 adds manual webhook retry; B3 adds list/detail/approve/reject/export."""
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import error
from app.db.models import Lead
from app.db.session import get_session
from app.services import webhook

router = APIRouter()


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
