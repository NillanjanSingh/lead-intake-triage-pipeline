import json

import pytest
from fastapi.testclient import TestClient

from app.api import ingest as ingest_module
from app.db.models import Lead
from app.main import app
from app.services.pipeline import IngestResult

client = TestClient(app, raise_server_exceptions=False)  # no `with`: lifespan (DB init) is skipped


def make_lead(status="AUTO_QUALIFIED"):
    return Lead(
        id="L1", status=status, routing_reason="why",
        extracted={"contact_name": "Rohan", "email": "rohan@acmelogistics.io", "company_name": "Acme Logistics",
                   "company_domain": "acmelogistics.io", "intent": "SALES", "urgency": "HIGH", "budget": "$8k",
                   "summary": "s", "confidence_score": 0.92, "missing_fields": []},
        enrichment={"domain_valid": True, "is_free_email": False, "website_live": True, "website_status_code": 200,
                    "website_title": "Acme", "enrichment_errors": []},
    )


@pytest.fixture
def pipeline(monkeypatch):
    """Replace the real pipeline (needs DB/LLM) and record how it was called."""
    calls = []
    state = {"result": IngestResult(make_lead(), duplicate=False)}

    async def fake(source, raw_text, external_id=None, **kw):
        calls.append((source, raw_text, external_id))
        if isinstance(state["result"], Exception):
            raise state["result"]
        return state["result"]

    monkeypatch.setattr(ingest_module, "ingest_lead", fake)
    return type("P", (), {"calls": calls, "state": state})


EXAMPLE = {"source": "email", "raw_text": "Hey team, I'm Rohan from Acme Logistics (rohan@acmelogistics.io)."}


# --- success shapes ---------------------------------------------------------

def test_new_lead_returns_201_with_contract_shape(pipeline):
    r = client.post("/api/ingest", json=EXAMPLE)
    assert r.status_code == 201
    body = r.json()
    assert set(body) == {"lead_id", "status", "duplicate", "extracted", "enrichment", "routing_reason"}
    assert body["status"] == "AUTO_QUALIFIED" and body["duplicate"] is False
    assert set(body["extracted"]) == {"contact_name", "email", "company_name", "company_domain", "intent",
                                      "urgency", "budget", "summary", "confidence_score", "missing_fields"}
    assert set(body["enrichment"]) == {"domain_valid", "is_free_email", "website_live", "website_status_code",
                                       "website_title", "enrichment_errors"}
    assert pipeline.calls == [("email", EXAMPLE["raw_text"], None)]


def test_duplicate_returns_200(pipeline):
    pipeline.state["result"] = IngestResult(make_lead(), duplicate=True)
    r = client.post("/api/ingest", json=EXAMPLE)
    assert r.status_code == 200 and r.json()["duplicate"] is True


def test_duplicate_still_processing_returns_202_not_an_invalid_status(pipeline):
    pipeline.state["result"] = IngestResult(make_lead("PENDING"), duplicate=True, still_processing=True)
    r = client.post("/api/ingest", json=EXAMPLE)
    assert r.status_code == 202 and r.headers["retry-after"] == "5"
    body = r.json()
    assert body["lead_id"] == "L1" and body["status"] == "PROCESSING" and body["duplicate"] is True


def test_passes_external_id_and_works_without_auth_or_cookies(pipeline):
    r = client.post("/api/ingest", json={**EXAMPLE, "external_id": "X-1"})
    assert r.status_code == 201 and pipeline.calls[0][2] == "X-1"
    assert "set-cookie" not in r.headers


def test_missing_source_is_passed_through_for_the_pipeline_default(pipeline):
    client.post("/api/ingest", json={"raw_text": "hello"})
    assert pipeline.calls[0][0] is None


# --- 400s: the task requires clear JSON errors for bad raw_text ---------------

@pytest.mark.parametrize("payload", [
    {"source": "email"},                      # missing
    {"source": "email", "raw_text": ""},      # empty
    {"source": "email", "raw_text": "   "},   # whitespace only
    {"source": "email", "raw_text": None},
    {"source": "email", "raw_text": 123},
    {"source": "email", "raw_text": ["a"]},
    {"source": "email", "raw_text": {"a": 1}},
    {"source": "email", "raw_text": True},
    {"source": "fax", "raw_text": "x"},       # invalid source
    {"source": ["email"], "raw_text": "x"},
    {"source": "email", "raw_text": "x", "external_id": {"a": 1}},
])
def test_bad_input_returns_400_json_not_422(payload):
    r = client.post("/api/ingest", json=payload)  # real validation, no fake pipeline needed
    assert r.status_code == 400
    body = r.json()
    assert body["error"] == "invalid_input" and body["message"] and body["field"] in {"raw_text", "source", "external_id"}
    assert "detail" not in body  # FastAPI's default 422 shape must never leak


def test_raw_text_errors_name_the_field():
    body = client.post("/api/ingest", json={"source": "email"}).json()
    assert body["field"] == "raw_text" and "raw_text" in body["message"]


@pytest.mark.parametrize("content", [b"not json", b"{broken", b"", b"\xff\xfe\x00", b"{'single': 'quotes'}"])
def test_invalid_json_returns_400(content):
    r = client.post("/api/ingest", content=content, headers={"content-type": "application/json"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_json"


@pytest.mark.parametrize("payload", [[], ["a"], "text", 5, None, True])
def test_non_object_body_returns_400(payload):
    r = client.post("/api/ingest", content=json.dumps(payload), headers={"content-type": "application/json"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_body"


def test_json_sent_with_wrong_content_type_is_still_handled():
    r = client.post("/api/ingest", content=json.dumps({"source": "email"}), headers={"content-type": "text/plain"})
    assert r.status_code == 400 and r.json()["field"] == "raw_text"


def test_oversized_body_returns_413():
    r = client.post("/api/ingest", json={"source": "email", "raw_text": "x" * 300_000})
    assert r.status_code == 413 and r.json()["error"] == "payload_too_large"


def test_raw_text_over_the_char_limit_returns_400():
    r = client.post("/api/ingest", json={"source": "email", "raw_text": "x" * 25_000})
    assert r.status_code == 400 and "too long" in r.json()["message"]


# --- robustness ---------------------------------------------------------------

def test_unexpected_exception_returns_json_500_without_leaking_details(pipeline):
    pipeline.state["result"] = RuntimeError("secret internal detail postgres://user:pw@host")
    r = client.post("/api/ingest", json=EXAMPLE)
    assert r.status_code == 500 and r.json()["error"] == "internal_error"
    assert "secret" not in r.text and "postgres" not in r.text


def test_get_is_not_allowed():
    assert client.get("/api/ingest").status_code == 405


def test_unicode_and_emoji_accepted(pipeline):
    r = client.post("/api/ingest", json={"source": "dm", "raw_text": "नमस्ते \U0001F600 héllo"})
    assert r.status_code == 201 and pipeline.calls[0][1] == "नमस्ते \U0001F600 héllo"


def test_cors_preflight_allows_the_frontend_origin():
    r = client.options("/api/ingest", headers={"origin": "http://localhost:5173",
                                               "access-control-request-method": "POST"})
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "http://localhost:5173"
