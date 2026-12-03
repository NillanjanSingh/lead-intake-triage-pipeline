"""POST /api/batches (upload a CSV) and GET /api/batches/{id} (poll per-row progress)."""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.api.common import error
from app.services import csv_batch
from app.services.csv_batch import CSVError

router = APIRouter()

# Allow multipart overhead on top of the file itself before refusing outright.
MAX_UPLOAD_BYTES = csv_batch.MAX_FILE_BYTES + 100_000


@router.post("/api/batches")
async def upload_batch(request: Request) -> JSONResponse:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_UPLOAD_BYTES:
        return error(413, "payload_too_large", f"CSV files are limited to {csv_batch.MAX_FILE_BYTES} bytes.")
    if csv_batch.store.active_count() >= csv_batch.MAX_ACTIVE_BATCHES:
        resp = error(429, "too_many_batches", "Other batches are still processing. Try again when they finish.")
        resp.headers["Retry-After"] = "30"
        return resp

    filename = "upload.csv"
    content_type = request.headers.get("content-type", "").lower()
    if content_type.startswith("multipart/form-data"):
        try:
            form = await request.form()
        except Exception:
            return error(400, "invalid_upload", "Could not read the multipart upload.")
        upload = form.get("file")
        if upload is None or isinstance(upload, str) or not hasattr(upload, "read"):
            return error(400, "invalid_upload", 'Send the CSV as a multipart field named "file".', "file")
        filename = upload.filename or filename
        data = await upload.read(csv_batch.MAX_FILE_BYTES + 1)
    else:  # raw body, e.g. curl --data-binary @leads.csv -H "Content-Type: text/csv"
        data = await request.body()
    if len(data) > csv_batch.MAX_FILE_BYTES:
        return error(413, "payload_too_large", f"CSV files are limited to {csv_batch.MAX_FILE_BYTES} bytes.")

    try:
        inputs = csv_batch.parse_csv(data)
    except CSVError as e:
        return error(400, "invalid_csv", str(e), "file")

    batch = csv_batch.create_batch(filename, inputs)
    csv_batch.start_batch(batch)
    return JSONResponse({**csv_batch.summarize(batch), "poll_url": f"/api/batches/{batch.id}"}, status_code=202)


@router.get("/api/batches/{batch_id}")
async def get_batch(batch_id: str) -> JSONResponse:
    batch = csv_batch.store.get(batch_id)
    if batch is None:
        return error(404, "not_found", "Batch not found. It may have expired or the server restarted; "
                     "leads that were already processed are still on the dashboard.")
    return JSONResponse({**csv_batch.summarize(batch), "rows": [csv_batch.row_view(s) for s in batch.rows]})
