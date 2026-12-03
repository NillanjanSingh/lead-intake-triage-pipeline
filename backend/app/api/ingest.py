"""POST /api/ingest: the open webhook endpoint (no auth, no cookies, per the task)."""
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.services.pipeline import InputError, ingest_lead, lead_response

log = logging.getLogger("ingest")
router = APIRouter()

MAX_BODY_BYTES = 256 * 1024  # raw_text is capped at 20k chars; this bounds everything else


def error(status: int, code: str, message: str, field: str | None = None) -> JSONResponse:
    body = {"error": code, "message": message}
    if field:
        body["field"] = field
    return JSONResponse(body, status_code=status)


@router.post("/api/ingest")
async def ingest(request: Request) -> JSONResponse:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return error(413, "payload_too_large", f"Request body exceeds {MAX_BODY_BYTES} bytes.")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:  # content-length can be absent or lie (chunked uploads)
        return error(413, "payload_too_large", f"Request body exceeds {MAX_BODY_BYTES} bytes.")

    try:
        payload = await request.json()
    except ValueError:  # JSONDecodeError and UnicodeDecodeError
        return error(400, "invalid_json", "Request body must be valid JSON.")
    if not isinstance(payload, dict):
        return error(400, "invalid_body", "Request body must be a JSON object, e.g. "
                     '{"source": "email", "raw_text": "..."}.')

    try:
        result = await ingest_lead(payload.get("source"), payload.get("raw_text"), payload.get("external_id"))
    except InputError as e:
        return error(400, "invalid_input", f"{e.field} {e.message}", e.field)

    if result.still_processing:
        # A duplicate whose original is still running: do not invent a status outside the contract.
        resp = JSONResponse(
            {
                "lead_id": result.lead.id,
                "status": "PROCESSING",
                "duplicate": True,
                "message": "This lead was already submitted and is still being processed. Retry shortly.",
            },
            status_code=202,
        )
        resp.headers["Retry-After"] = "5"
        return resp

    return JSONResponse(lead_response(result.lead, result.duplicate), status_code=200 if result.duplicate else 201)
