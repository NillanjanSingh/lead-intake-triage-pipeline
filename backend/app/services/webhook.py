"""Outbound webhook delivery. Implemented in step B2; the pipeline already calls this hook."""
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Lead


async def notify_lead(session: AsyncSession, lead: Lead) -> None:
    """Deliver an AUTO_QUALIFIED / APPROVED lead to the configured webhook. No-op until B2."""
    return None
