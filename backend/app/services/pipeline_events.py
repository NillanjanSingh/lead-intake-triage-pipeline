"""Audit-trail helper shared by the pipeline and the webhook module."""
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Event


def add_event(session: AsyncSession, lead_id: str, step: str, detail: dict | None = None) -> None:
    # Timestamp set in Python: Postgres now() is frozen for a whole transaction,
    # which would give every event in one commit the same time.
    session.add(Event(lead_id=lead_id, step=step, detail=detail, created_at=datetime.now(timezone.utc)))
