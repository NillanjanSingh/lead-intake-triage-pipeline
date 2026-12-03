"""Bulk CSV ingestion: parse, validate, then run rows through the shared pipeline with
controlled concurrency. A bad row fails alone and never stops the rest of the file.

Pacing (so 25-50 rows cannot trip LLM/DNS/HTTP rate limits):
  * at most CONCURRENCY rows in flight (asyncio.Semaphore)
  * row starts are staggered by STAGGER seconds
  * the LLM itself is additionally paced by the process-wide limiter in services/llm.py

Batch state lives in memory (single instance, free tier). The leads themselves are in
Postgres, so nothing is lost if the server restarts; only the progress view is.
"""
import asyncio
import csv
import io
import logging
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.services import pipeline
from app.services.pipeline import InputError

log = logging.getLogger("batch")

MAX_FILE_BYTES = 1_000_000
MAX_ROWS = 100
CONCURRENCY = 3
STAGGER = 0.35
ROW_TIMEOUT = 90.0
MAX_ACTIVE_BATCHES = 2
MAX_STORED_BATCHES = 25
REQUIRED_HEADERS = ("source", "raw_text")
KNOWN_HEADERS = ("source", "raw_text", "external_id")


class CSVError(ValueError):
    """The file as a whole is unusable (maps to HTTP 400). Row-level problems never raise this."""


@dataclass
class RowInput:
    row: int  # 1-based position among the data rows (the header is not counted)
    source: str | None
    raw_text: str | None
    external_id: str | None
    parse_error: str | None = None


@dataclass
class RowState:
    row: int
    preview: str
    status: str = "queued"  # queued -> processing -> done | failed
    lead_id: str | None = None
    lead_status: str | None = None
    duplicate: bool = False
    error: str | None = None


@dataclass
class Batch:
    id: str
    filename: str
    inputs: list[RowInput]
    rows: list[RowState]
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None
    task: asyncio.Task | None = None

    @property
    def finished(self) -> bool:
        return self.finished_at is not None


def parse_csv(data: bytes) -> list[RowInput]:
    """Validate headers and split into rows. Raises CSVError for whole-file problems."""
    if len(data) > MAX_FILE_BYTES:
        raise CSVError(f"File is too large ({len(data)} bytes; max {MAX_FILE_BYTES}).")
    try:
        text = data.decode("utf-8-sig")  # tolerate the BOM Excel adds
    except UnicodeDecodeError:
        raise CSVError("File must be UTF-8 encoded (in Excel: Save As > CSV UTF-8).")
    text = text.replace("\x00", "")
    if not text.strip():
        raise CSVError("File is empty.")

    try:
        reader = csv.reader(io.StringIO(text, newline=""))
        header_row = next(reader, None)
        if header_row is None:
            raise CSVError("File is empty.")
        headers = [h.strip().lower() for h in header_row]
        missing = [h for h in REQUIRED_HEADERS if h not in headers]
        if missing:
            raise CSVError(f"Missing required column(s): {', '.join(missing)}. "
                           f"Found: {', '.join(h or '(blank)' for h in headers)}. "
                           f"Expected: source, raw_text and optionally external_id.")
        dupes = sorted({h for h in headers if h and headers.count(h) > 1})
        if dupes:
            raise CSVError(f"Duplicate column(s): {', '.join(dupes)}.")
        index = {h: headers.index(h) for h in KNOWN_HEADERS if h in headers}

        rows: list[RowInput] = []
        for cells in reader:
            if not any(c.strip() for c in cells):
                continue  # blank line
            n = len(rows) + 1
            if n > MAX_ROWS:
                raise CSVError(f"Too many rows (more than {MAX_ROWS}). Split the file into smaller batches.")
            if len(cells) > len(headers):
                rows.append(RowInput(n, None, None, None, parse_error=(
                    f"Row has {len(cells)} columns but the header has {len(headers)}. "
                    f"Text containing commas must be wrapped in double quotes.")))
                continue

            def cell(name: str) -> str | None:
                i = index.get(name)
                return cells[i] if i is not None and i < len(cells) else None
            rows.append(RowInput(n, cell("source"), cell("raw_text"), cell("external_id")))
    except csv.Error as e:
        raise CSVError(f"Malformed CSV: {e}")
    if not rows:
        raise CSVError("File has a header but no data rows.")
    return rows


def create_batch(filename: str, inputs: list[RowInput]) -> Batch:
    rows = []
    for inp in inputs:
        preview = (inp.raw_text or "").strip().replace("\n", " ")[:60]
        state = RowState(row=inp.row, preview=preview)
        if inp.parse_error:
            state.status, state.error = "failed", inp.parse_error
        rows.append(state)
    return Batch(id=uuid.uuid4().hex[:12], filename=filename[:200], inputs=inputs, rows=rows)


class StartGate:
    """Spaces the start of row processing by `interval` seconds."""

    def __init__(self, interval: float):
        self.interval = interval
        self._next = 0.0

    async def wait(self) -> None:
        loop = asyncio.get_running_loop()
        start = max(loop.time(), self._next)
        self._next = start + self.interval
        if start > loop.time():
            await asyncio.sleep(start - loop.time())


async def _process_row(inp: RowInput, state: RowState, sem: asyncio.Semaphore, gate: StartGate, ingest) -> None:
    async with sem:
        await gate.wait()
        state.status = "processing"
        try:
            async with asyncio.timeout(ROW_TIMEOUT):
                result = await ingest(inp.source, inp.raw_text, inp.external_id)
            state.lead_id = result.lead.id
            state.lead_status = "PROCESSING" if result.still_processing else result.lead.status
            state.duplicate = result.duplicate
            state.status = "done"
        except InputError as e:
            state.status, state.error = "failed", f"{e.field} {e.message}"
        except TimeoutError:
            state.status = "failed"
            state.error = f"Timed out after {ROW_TIMEOUT:.0f}s. The lead may still complete; check the dashboard."
        except Exception as e:  # one bad row must never take down the batch
            log.exception("Row %s failed", inp.row)
            state.status, state.error = "failed", f"Internal error ({type(e).__name__})"


async def run_batch(batch: Batch, ingest=None) -> None:
    ingest = ingest or pipeline.ingest_lead  # looked up at call time so tests can swap it
    sem, gate = asyncio.Semaphore(CONCURRENCY), StartGate(STAGGER)
    try:
        await asyncio.gather(
            *(_process_row(i, s, sem, gate, ingest) for i, s in zip(batch.inputs, batch.rows) if s.status == "queued"),
            return_exceptions=True,
        )
    finally:
        for s in batch.rows:  # nothing may be left looking 'in progress' if the run was cut short
            if s.status in ("queued", "processing"):
                s.status, s.error = "failed", "Processing was interrupted."
        batch.finished_at = datetime.now(timezone.utc)


def summarize(batch: Batch) -> dict:
    by_status: dict[str, int] = {}
    for s in batch.rows:
        if s.lead_status:
            by_status[s.lead_status] = by_status.get(s.lead_status, 0) + 1
    finished = sum(1 for s in batch.rows if s.status in ("done", "failed"))
    return {
        "batch_id": batch.id,
        "filename": batch.filename,
        "status": "done" if batch.finished else "running",
        "total": len(batch.rows),
        "finished": finished,
        "succeeded": sum(1 for s in batch.rows if s.status == "done"),
        "failed": sum(1 for s in batch.rows if s.status == "failed"),
        "duplicates": sum(1 for s in batch.rows if s.duplicate),
        "by_lead_status": by_status,
        "created_at": batch.created_at.isoformat(),
        "finished_at": batch.finished_at.isoformat() if batch.finished_at else None,
    }


def row_view(s: RowState) -> dict:
    return {"row": s.row, "status": s.status, "preview": s.preview, "lead_id": s.lead_id,
            "lead_status": s.lead_status, "duplicate": s.duplicate, "error": s.error}


class BatchStore:
    def __init__(self) -> None:
        self._batches: OrderedDict[str, Batch] = OrderedDict()

    def active_count(self) -> int:
        return sum(1 for b in self._batches.values() if not b.finished)

    def add(self, batch: Batch) -> None:
        self._batches[batch.id] = batch
        while len(self._batches) > MAX_STORED_BATCHES:
            oldest_done = next((k for k, b in self._batches.items() if b.finished), None)
            if oldest_done is None:
                break
            del self._batches[oldest_done]

    def get(self, batch_id: str) -> Batch | None:
        return self._batches.get(batch_id)

    def clear(self) -> None:
        self._batches.clear()


store = BatchStore()


def start_batch(batch: Batch) -> None:
    store.add(batch)
    batch.task = asyncio.create_task(run_batch(batch))  # keep the reference: unreferenced tasks can be garbage collected
