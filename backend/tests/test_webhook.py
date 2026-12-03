from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.api import leads as leads_module
from app.api import settings as settings_module
from app.db.models import Lead
from app.db.session import get_session
from app.main import app
from app.services import webhook
from app.services.webhook import DELIVERABLE, build_payload, mask_url

client = TestClient(app, raise_server_exceptions=False)


def make_lead(status="AUTO_QUALIFIED"):
    return Lead(
        id="L1", source="email", status=status, routing_reason="why", created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        extracted={"contact_name": "Aarav", "email": "aarav@northstar.ai", "company_name": "Northstar Robotics",
                   "company_domain": "northstar.ai", "intent": "SALES", "urgency": "MEDIUM", "budget": "$12k",
                   "summary": "Wants a workflow integration.", "confidence_score": 0.95, "missing_fields": []},
        enrichment={"domain_valid": True, "is_free_email": False, "website_live": True, "website_status_code": 200,
                    "website_title": "Northstar", "enrichment_errors": []},
    )


# --- pure helpers --------------------------------------------------------------

def test_mask_url_hides_the_secret_token():
    m = mask_url("https://discord.com/api/webhooks/123456/SECRET_TOKEN_abc")
    assert m == "https://discord.com/…" and "SECRET" not in m and "123456" not in m
    assert mask_url("http://hooks.example.com/x?key=1") == "http://hooks.example.com/…"


def test_only_qualified_and_approved_leads_are_deliverable():
    assert set(DELIVERABLE) == {"AUTO_QUALIFIED", "APPROVED"}
    assert DELIVERABLE["AUTO_QUALIFIED"] != DELIVERABLE["APPROVED"]


def test_payload_has_structured_lead_event_and_chat_friendly_summary():
    p = build_payload(make_lead(), "lead.auto_qualified")
    assert p["event"] == "lead.auto_qualified" and p["lead_id"] == "L1" and p["status"] == "AUTO_QUALIFIED"
    assert p["extracted"]["email"] == "aarav@northstar.ai" and p["enrichment"]["website_live"] is True
    assert p["source"] == "email" and p["routing_reason"] == "why"
    assert p["text"] == p["content"] and "Aarav" in p["text"] and "Northstar Robotics" in p["text"]  # Slack + Discord
    assert p["created_at"].startswith("2026-01-01") and p["sent_at"]


def test_payload_survives_a_lead_with_no_extraction():
    p = build_payload(Lead(id="L2", source="dm", status="APPROVED"), "lead.approved")
    assert p["extracted"] is None and "unknown contact" in p["text"]


def test_payload_summary_is_length_capped():
    lead = make_lead()
    lead.extracted["summary"] = "x" * 5000
    assert len(build_payload(lead, "lead.approved")["text"]) <= 1800


# --- settings endpoint -----------------------------------------------------------

@pytest.fixture
def store(monkeypatch):
    state = {"url": None}

    async def fake_get(session): return state["url"]

    async def fake_set(session, url): state["url"] = url

    async def fake_session():
        yield None

    async def fake_assert(url, *a, **k):
        from app.services.ssrf import assert_safe_url
        await assert_safe_url(url, resolver=lambda h, p: _pub(h, p))

    monkeypatch.setattr(webhook, "get_webhook_url", fake_get)
    monkeypatch.setattr(webhook, "set_webhook_url", fake_set)
    monkeypatch.setattr(settings_module, "assert_safe_url", fake_assert)
    app.dependency_overrides[get_session] = fake_session
    yield state
    app.dependency_overrides.clear()


async def _pub(host, port):
    return {"internal.test": ["10.0.0.5"]}.get(host, ["93.184.216.34"])


def test_settings_start_unconfigured(store):
    assert client.get("/api/settings").json() == {"webhook_configured": False, "webhook_url_masked": None}


def test_set_get_and_clear_webhook_url_never_echoes_the_secret(store):
    url = "https://discord.com/api/webhooks/1/SECRET"
    r = client.put("/api/settings", json={"webhook_url": url})
    assert r.status_code == 200 and r.json() == {"webhook_configured": True, "webhook_url_masked": "https://discord.com/…"}
    assert store["url"] == url
    assert "SECRET" not in client.get("/api/settings").text
    for empty in ("", "   ", None):
        assert client.put("/api/settings", json={"webhook_url": empty}).json()["webhook_configured"] is False
        store["url"] = url


@pytest.mark.parametrize("bad,why", [
    ("file:///etc/passwd", "Scheme"), ("ftp://example.com/x", "Scheme"), ("gopher://example.com", "Scheme"),
    ("http://127.0.0.1/hook", "blocked"), ("http://169.254.169.254/latest", "blocked"),
    ("http://internal.test/hook", "blocked"), ("http://[::1]/", "blocked"), ("https://user:pw@example.com/", "Credentials"),
    ("https://example.com:6379/", "Port"), ("not a url", "Scheme"),
])
def test_unsafe_webhook_urls_are_rejected(store, bad, why):
    r = client.put("/api/settings", json={"webhook_url": bad})
    assert r.status_code == 400 and r.json()["field"] == "webhook_url" and why in r.json()["message"]
    assert store["url"] is None  # nothing was saved


@pytest.mark.parametrize("body", [{"webhook_url": 5}, {"webhook_url": ["x"]}, {"other": 1}, [], "str"])
def test_bad_settings_bodies_return_400(store, body):
    assert client.put("/api/settings", json=body).status_code == 400


def test_overlong_url_rejected(store):
    assert client.put("/api/settings", json={"webhook_url": "https://example.com/" + "a" * 3000}).status_code == 400


# --- retry endpoint -----------------------------------------------------------------

class FakeSession:
    def __init__(self, lead): self.lead = lead
    async def get(self, model, key): return self.lead if key == "L1" else None


@pytest.fixture
def retry_env(monkeypatch):
    holder = {"lead": make_lead(), "url": "https://hook.example.com/x", "delivery": None}

    async def fake_session():
        yield FakeSession(holder["lead"])

    async def fake_get(session): return holder["url"]

    async def fake_deliver(session, lead, **kw): return holder["delivery"]

    monkeypatch.setattr(webhook, "get_webhook_url", fake_get)
    monkeypatch.setattr(webhook, "deliver_lead", fake_deliver)
    app.dependency_overrides[get_session] = fake_session
    yield holder
    app.dependency_overrides.clear()


def test_retry_unknown_lead_404(retry_env):
    r = client.post("/api/leads/nope/webhook/retry")
    assert r.status_code == 404 and r.json()["error"] == "not_found"


@pytest.mark.parametrize("status", ["NEEDS_REVIEW", "REJECTED", "PENDING"])
def test_retry_refuses_non_deliverable_leads_409(retry_env, status):
    retry_env["lead"] = make_lead(status)
    r = client.post("/api/leads/L1/webhook/retry")
    assert r.status_code == 409 and r.json()["error"] == "not_deliverable"


def test_retry_without_configured_url_409(retry_env):
    retry_env["url"] = None
    assert client.post("/api/leads/L1/webhook/retry").json()["error"] == "no_webhook_configured"


def test_retry_reports_success_and_failure(retry_env):
    from app.db.models import WebhookDelivery
    retry_env["delivery"] = WebhookDelivery(lead_id="L1", url="x", status_code=200, error=None, attempt=2)
    assert client.post("/api/leads/L1/webhook/retry").json() == {
        "lead_id": "L1", "delivered": True, "attempt": 2, "status_code": 200, "error": None}
    retry_env["delivery"] = WebhookDelivery(lead_id="L1", url="x", status_code=500, error="HTTP 500: boom", attempt=3)
    body = client.post("/api/leads/L1/webhook/retry").json()
    assert body["delivered"] is False and body["attempt"] == 3 and body["error"] == "HTTP 500: boom"
