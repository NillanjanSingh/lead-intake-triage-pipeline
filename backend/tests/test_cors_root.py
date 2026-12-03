import pytest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from starlette.applications import Starlette

from app.core.config import parse_origins
from app.main import app

client = TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("value,expected", [
    ("http://localhost:5173", ["http://localhost:5173"]),
    ("https://a.vercel.app/", ["https://a.vercel.app"]),                       # pasted with trailing slash
    ("https://a.app, https://b.app//,  http://localhost:5173", ["https://a.app", "https://b.app", "http://localhost:5173"]),
    ("", []), (" , ,", []),
])
def test_parse_origins(value, expected):
    assert parse_origins(value) == expected


def test_root_describes_the_service_for_anyone_opening_the_bare_url():
    r = client.get("/")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["docs"] == "/docs" and "/api/ingest" in body["ingest"]


def test_health_and_docs_are_reachable():
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/docs").status_code == 200


def preflight(origin):
    return client.options("/api/ingest", headers={"origin": origin, "access-control-request-method": "POST"})


def test_configured_origin_allowed_unknown_origin_not():
    ok = preflight("http://localhost:5173")  # the default FRONTEND_ORIGIN
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
    bad = preflight("https://evil.example")
    assert "access-control-allow-origin" not in bad.headers


def test_multiple_origins_and_regex_supported_by_the_middleware_config():
    # Build the same middleware settings main.py uses, with several origins plus a preview regex.
    mini = Starlette()
    mini.add_middleware(CORSMiddleware, allow_origins=parse_origins("https://prod.app/, http://localhost:5173"),
                        allow_origin_regex=r"https://lead-triage-.*\.vercel\.app", allow_methods=["*"], allow_headers=["*"])
    c = TestClient(mini)

    def allowed(origin):
        r = c.options("/x", headers={"origin": origin, "access-control-request-method": "POST"})
        return r.headers.get("access-control-allow-origin")
    assert allowed("https://prod.app") == "https://prod.app"
    assert allowed("http://localhost:5173") == "http://localhost:5173"
    assert allowed("https://lead-triage-git-main-me.vercel.app") == "https://lead-triage-git-main-me.vercel.app"
    assert allowed("https://evil.vercel.app") is None
