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


def to_async_url(url: str) -> str:
    """Turn a Neon/libpq URL into a SQLAlchemy asyncpg URL.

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
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-flash-lite-latest")
    # Tried (in order) when the primary model is rate limited, retired or failing. Quota is per model.
    gemini_fallback_models: list[str] = [
        m.strip() for m in os.getenv("GEMINI_FALLBACK_MODELS", "gemini-3.1-flash-lite,gemini-3.5-flash-lite").split(",")
        if m.strip()
    ]
    # Minimum spacing between ANY two Gemini calls from this process (shared by all channels).
    gemini_min_interval: float = float(os.getenv("GEMINI_MIN_INTERVAL", "0.35"))
    frontend_origin: str = os.getenv("FRONTEND_ORIGIN", "http://localhost:5173")


settings = Settings()
