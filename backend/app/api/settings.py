"""GET/PUT /api/settings: the outbound webhook destination (open, per the task)."""
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import error
from app.db.session import get_session
from app.services import webhook
from app.services.ssrf import UnsafeURLError, assert_safe_url

router = APIRouter()


def view(url: str | None) -> dict:
    # The URL itself is never returned: it often embeds a secret token and the dashboard is open.
    return {"webhook_configured": bool(url), "webhook_url_masked": webhook.mask_url(url) if url else None}


@router.get("/api/settings")
async def get_settings(session: AsyncSession = Depends(get_session)) -> JSONResponse:
    return JSONResponse(view(await webhook.get_webhook_url(session)))


@router.put("/api/settings")
async def put_settings(request: Request, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    try:
        payload = await request.json()
    except ValueError:
        return error(400, "invalid_json", "Request body must be valid JSON.")
    if not isinstance(payload, dict) or "webhook_url" not in payload:
        return error(400, "invalid_body", 'Body must be a JSON object with a "webhook_url" key.', "webhook_url")

    url = payload["webhook_url"]
    if url is None or (isinstance(url, str) and not url.strip()):
        await webhook.set_webhook_url(session, None)  # empty value clears the setting
        return JSONResponse(view(None))
    if not isinstance(url, str):
        return error(400, "invalid_input", "webhook_url must be a string.", "webhook_url")
    url = url.strip()
    if len(url) > webhook.MAX_URL_CHARS:
        return error(400, "invalid_input", f"webhook_url is too long (max {webhook.MAX_URL_CHARS} characters).", "webhook_url")
    try:
        await assert_safe_url(url)  # http/https only, public hosts only
    except UnsafeURLError as e:
        return error(400, "invalid_input", f"webhook_url is not allowed: {e}", "webhook_url")

    await webhook.set_webhook_url(session, url)
    return JSONResponse(view(url))
