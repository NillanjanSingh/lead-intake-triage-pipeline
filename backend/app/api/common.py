from fastapi.responses import JSONResponse


def error(status: int, code: str, message: str, field: str | None = None) -> JSONResponse:
    """The one error shape every endpoint returns: {"error", "message", optional "field"}."""
    body = {"error": code, "message": message}
    if field:
        body["field"] = field
    return JSONResponse(body, status_code=status)
