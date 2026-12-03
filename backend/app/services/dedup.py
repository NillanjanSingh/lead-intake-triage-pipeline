"""Deduplication: the same lead arriving twice (form, CSV or webhook) is stored once.

Identity is a SHA-256 content hash with a UNIQUE index in Postgres, so the
database, not application code, guarantees uniqueness even under concurrency.

The row is *claimed* (inserted as PENDING) before any LLM/DNS/webhook work. Two
simultaneous submissions therefore cannot both spend LLM quota: the loser's
INSERT violates the unique index and it gets the winner's row back as a duplicate.
"""
import asyncio
import hashlib
import unicodedata
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Lead

# How long a duplicate waits for the original to finish. The slowest pipeline run is
# about 2 x (3s + 8s) (LLM: a slow model, then the backup raced against it, with one retry) + 5s
# (enrichment) = 27s, so 35s covers it.
WAIT_FOR_ORIGINAL = 35.0

# A claim that never finished (process crashed mid-pipeline) is retried after this long.
STALE_CLAIM_AFTER = timedelta(minutes=2)


# A lead whose extraction failed (LLM outage) or whose pipeline crashed sits in NEEDS_REVIEW with
# no real data. Sending the same text again is the natural "try again", so after this pause it
# re-runs instead of returning the failure forever. The pause stops repeat submissions (or a
# re-uploaded CSV) from hammering the LLM while it is down.
RETRY_FAILED_AFTER = timedelta(seconds=30)
FAILED_REASON_PREFIXES = ("Extraction failed", "Pipeline error")


@dataclass
class ClaimResult:
    lead: Lead
    is_new: bool  # True: caller owns the lead and must process it. False: duplicate, skip all work.
    # Duplicate whose text differs from the stored lead (possible correction sent under
    # the same external_id). We keep the original but the pipeline should note it in the trace.
    text_differs: bool = False
    retried: bool = False  # True: an earlier failed lead was taken over for reprocessing (is_new is also True)


def normalize_text(text: str) -> str:
    """Unicode-normalise, lowercase, collapse all whitespace runs."""
    return " ".join(unicodedata.normalize("NFKC", text).lower().split())


def compute_content_hash(source: str, raw_text: str, external_id: str | None = None) -> str:
    """Stable identity for a lead.

    With an external_id, identity is (source, external_id): the sender's own
    ID wins over text, so a re-sent lead with edited wording is still a duplicate.
    Otherwise it is (source, normalised text), so casing/spacing differences
    do not defeat dedup but a different channel is a different lead.
    """
    src = source.strip().lower()
    ext = (external_id or "").strip()
    basis = f"{src}:ext:{ext}" if ext else f"{src}:{normalize_text(raw_text)}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


async def get_by_hash(session: AsyncSession, content_hash: str) -> Lead | None:
    result = await session.execute(
        select(Lead).where(Lead.content_hash == content_hash).execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def _reclaim_if_stale(session: AsyncSession, lead: Lead) -> bool:
    """Atomically take over a PENDING lead abandoned by a crashed worker.

    The conditional UPDATE means that if two workers try at once, exactly one wins.
    """
    result = await session.execute(
        update(Lead)
        .where(Lead.id == lead.id, Lead.status == "PENDING", Lead.updated_at < func.now() - STALE_CLAIM_AFTER)
        .values(updated_at=func.now())
        .returning(Lead.id)
    )
    won = result.first() is not None
    await session.commit()
    return won


async def _reclaim_if_failed(session: AsyncSession, lead: Lead) -> bool:
    """Atomically move a failed-extraction lead back to PENDING so it can be reprocessed.

    Only a lead that is still NEEDS_REVIEW *because it failed* qualifies (a reviewer's approve/reject
    changes the status, so handled leads are never touched), and only one caller can win.
    """
    failed = or_(*[Lead.routing_reason.startswith(p) for p in FAILED_REASON_PREFIXES])
    result = await session.execute(
        update(Lead)
        .where(Lead.id == lead.id, Lead.status == "NEEDS_REVIEW", failed,
               Lead.updated_at < func.now() - RETRY_FAILED_AFTER)
        .values(status="PENDING", updated_at=func.now())
        .returning(Lead.id)
    )
    won = result.first() is not None
    await session.commit()
    return won


async def claim_lead(
    session: AsyncSession, source: str, raw_text: str, external_id: str | None = None
) -> ClaimResult:
    """Insert the lead as PENDING, or return the existing one as a duplicate."""
    content_hash = compute_content_hash(source, raw_text, external_id)

    existing = await get_by_hash(session, content_hash)
    if existing:
        stale = existing.status == "PENDING" and await _reclaim_if_stale(session, existing)
        retry = (not stale and existing.status == "NEEDS_REVIEW"
                 and await _reclaim_if_failed(session, existing))
        owned = stale or retry
        differs = normalize_text(existing.raw_text) != normalize_text(raw_text)
        return ClaimResult(existing, is_new=owned, text_differs=differs and not owned, retried=retry)

    lead = Lead(
        source=source.strip().lower(),
        raw_text=raw_text,
        content_hash=content_hash,
        external_id=(external_id or "").strip() or None,
        status="PENDING",
    )
    try:
        async with session.begin_nested():  # savepoint: a lost race must not poison the session
            session.add(lead)
        await session.commit()
        return ClaimResult(lead, is_new=True)
    except IntegrityError:
        # Another request inserted the same hash between our SELECT and INSERT.
        winner = await get_by_hash(session, content_hash)
        if winner is None:
            raise
        differs = normalize_text(winner.raw_text) != normalize_text(raw_text)
        return ClaimResult(winner, is_new=False, text_differs=differs)


async def wait_until_processed(
    session: AsyncSession, lead_id: str, timeout: float = WAIT_FOR_ORIGINAL, interval: float = 0.5
) -> Lead:
    """For a duplicate: wait until the original finishes so the caller gets the final result.

    Returns the lead as soon as its status leaves PENDING, or as-is when the timeout
    expires (the original is still running or crashed; a later retry will get the result
    or reclaim a stale claim).
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        result = await session.execute(
            select(Lead).where(Lead.id == lead_id).execution_options(populate_existing=True)
        )
        lead = result.scalar_one_or_none()
        if lead is None:
            raise LookupError(f"lead {lead_id} disappeared while waiting")
        await session.commit()  # end the read transaction so the next poll sees fresh data
        if lead.status != "PENDING" or loop.time() >= deadline:
            return lead
        await asyncio.sleep(interval)
