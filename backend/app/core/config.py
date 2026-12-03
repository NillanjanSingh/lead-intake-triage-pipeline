"""Reads configuration from environment variables (and backend/.env if present)."""
import os
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


def _load_env_file(path: Path) -> None:
    # Minimal .env loader; real environment variables take precedence.
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file(ENV_FILE)


def parse_origins(value: str) -> list[str]:
    """'https://a.app/, https://b.app' -> ['https://a.app', 'https://b.app'].

    A pasted URL often ends in '/', which would never match the browser's Origin header
    (origins have no path), so trailing slashes are removed.
    """
    return [o.strip().rstrip("/") for o in value.split(",") if o.strip()]


def to_async_url(url: str) -> str:
    """Turn a hosted-Postgres (libpq-style) URL into a SQLAlchemy asyncpg URL.

    asyncpg rejects libpq-only query params (sslmode, channel_binding), so they
    are dropped here; TLS is enabled separately in the engine's connect_args.
    """
    if not url:
        return ""
    parts = urlsplit(url)
    scheme = "postgresql+asyncpg" if parts.scheme in ("postgres", "postgresql") else parts.scheme
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("sslmode", "channel_binding")]
    return urlunsplit((scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


class Settings:
    database_url: str = os.getenv("DATABASE_URL", "")
    async_database_url: str = to_async_url(os.getenv("DATABASE_URL", ""))
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    # Tried (in order) when the primary model is rate limited, retired or failing. Quota is per model.
    gemini_fallback_models: list[str] = [
        m.strip() for m in os.getenv("GEMINI_FALLBACK_MODELS", "gemini-flash-lite-latest,gemini-3.1-flash-lite").split(",")
        if m.strip()
    ]
    # Minimum spacing between ANY two Gemini calls from this process (shared by all channels).
    gemini_min_interval: float = float(os.getenv("GEMINI_MIN_INTERVAL", "0.35"))
    # Comma-separated list, e.g. "https://app.vercel.app,http://localhost:5173".
    frontend_origins: list[str] = parse_origins(os.getenv("FRONTEND_ORIGIN", "http://localhost:5173"))
    # Optional regex for preview deployments, e.g. "https://lead-triage-.*\\.vercel\\.app".
    frontend_origin_regex: str | None = os.getenv("FRONTEND_ORIGIN_REGEX") or None


settings = Settings()
