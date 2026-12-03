import asyncio
import json

import httpx

from app.core.config import settings
from app.services import llm
from app.services.llm import extract, fallback_extraction, ground

RAW = ("Hey team, I'm Rohan from Acme Logistics (rohan@acmelogistics.io). Looking to automate our invoice "
       "processing ASAP. Budget around $8k, need something live next month.")

GOOD = {
    "contact_name": "Rohan", "email": "rohan@acmelogistics.io", "company_name": "Acme Logistics",
    "company_domain": "acmelogistics.io", "intent": "SALES", "urgency": "HIGH", "budget": "$8k",
    "summary": "Wants invoice automation.", "confidence_score": 0.93, "missing_fields": [],
}


_real_sleep = asyncio.sleep


def run(coro):
    return asyncio.run(coro)


async def _no_sleep(_seconds):
    await _real_sleep(0)


def gemini_reply(payload) -> httpx.Response:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]}}]})


def run_extract(handler, raw=RAW, monkeypatch=None):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await extract(raw, "email", client=c)
    return run(go())


def setup_function(_):
    settings.gemini_api_key = "test-key"
    settings.gemini_fallback_models = []
    settings.gemini_min_interval = 0
    llm.limiter.reset()


# --- success path -------------------------------------------------------------

def test_valid_response_first_try():
    calls = []

    def handler(req):
        calls.append(req)
        return gemini_reply(GOOD)
    r = run_extract(handler)
    assert not r.failed and len(calls) == 1
    assert r.extracted["email"] == "rohan@acmelogistics.io" and r.extracted["missing_fields"] == []
    assert calls[0].headers["x-goog-api-key"] == "test-key"
    assert "test-key" not in str(calls[0].url)  # key must never be in the URL


def test_request_forces_json_schema_and_zero_temperature():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return gemini_reply(GOOD)
    run_extract(handler)
    cfg = seen["generationConfig"]
    assert cfg["responseMimeType"] == "application/json" and cfg["temperature"] == 0
    assert "intent" in cfg["responseSchema"]["properties"]
    assert "<message>" in seen["contents"][0]["parts"][0]["text"]


def test_markdown_fenced_json_tolerated():
    assert not run_extract(lambda r: gemini_reply("```json\n" + json.dumps(GOOD) + "\n```")).failed


# --- repair retry -------------------------------------------------------------

def test_malformed_json_then_repair_succeeds_and_error_is_fed_back():
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content))
        return gemini_reply("{not json" if len(bodies) == 1 else GOOD)
    r = run_extract(handler)
    assert not r.failed and len(bodies) == 2
    repair_turns = " ".join(p["text"] for c in bodies[1]["contents"] for p in c["parts"])
    assert "previous reply was invalid" in repair_turns and "{not json" in repair_turns
    assert any(t.get("repaired") for t in r.trace)


def test_missing_key_triggers_repair():
    bad = {k: v for k, v in GOOD.items() if k != "intent"}
    calls = []

    def handler(req):
        calls.append(1)
        return gemini_reply(bad if len(calls) == 1 else GOOD)
    r = run_extract(handler)
    assert not r.failed and len(calls) == 2
    assert "intent" in r.trace[0]["error"]


def test_invalid_enum_and_out_of_range_confidence_rejected():
    for bad in ({**GOOD, "intent": "BUY_NOW"}, {**GOOD, "confidence_score": 1.7}, {**GOOD, "confidence_score": "high"}):
        r = run_extract(lambda req, bad=bad: gemini_reply(bad))
        assert r.failed


def test_two_bad_outputs_fall_back_with_parser_error_logged():
    calls = []

    def handler(req):
        calls.append(1)
        return gemini_reply("garbage")
    r = run_extract(handler)
    assert r.failed and len(calls) == 2  # exactly one retry, no loop
    assert r.extracted["intent"] == "UNKNOWN" and r.extracted["confidence_score"] == 0
    assert r.trace[0]["error"] and "garbage" in r.trace[0]["raw_output"]
    assert r.trace[-1]["step"] == "llm_fallback"


# --- provider failures --------------------------------------------------------

def test_timeout_then_success(monkeypatch):
    monkeypatch.setattr(llm.asyncio, "sleep", _no_sleep)
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow")
        return gemini_reply(GOOD)
    r = run_extract(handler)
    assert not r.failed and "timeout" in r.trace[0]["error"]


def test_timeout_both_attempts_falls_back(monkeypatch):
    monkeypatch.setattr(llm.asyncio, "sleep", _no_sleep)

    def handler(req):
        raise httpx.ConnectTimeout("slow")
    r = run_extract(handler)
    assert r.failed and r.extracted["missing_fields"]


def test_http_429_and_500_fall_back(monkeypatch):
    monkeypatch.setattr(llm.asyncio, "sleep", _no_sleep)
    for status in (429, 500, 503):
        calls = []
        r = run_extract(lambda req, s=status: calls.append(1) or httpx.Response(s, text="nope"))
        assert r.failed and f"HTTP {status}" in r.trace[0]["error"] and len(calls) == 2  # retried once


def test_permanent_4xx_is_not_retried():
    for status in (400, 401, 403, 404):
        calls = []
        r = run_extract(lambda req, s=status: calls.append(1) or httpx.Response(s, text="nope"))
        assert r.failed and len(calls) == 1


def test_blocked_prompt_empty_candidates_falls_back(monkeypatch):
    monkeypatch.setattr(llm.asyncio, "sleep", _no_sleep)
    r = run_extract(lambda req: httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}))
    assert r.failed and "no usable candidate" in r.trace[0]["error"]


def test_missing_api_key_falls_back_without_calling():
    settings.gemini_api_key = ""
    calls = []
    r = run_extract(lambda req: calls.append(1) or gemini_reply(GOOD))
    assert r.failed and not calls and "GEMINI_API_KEY" in r.trace[0]["error"] and len(r.trace) == 2


def test_fallback_shape_matches_contract():
    fb = fallback_extraction("x")
    assert fb["intent"] == "UNKNOWN" and fb["confidence_score"] == 0 and fb["urgency"] == "LOW"
    assert set(fb["missing_fields"]) == {"contact_name", "email", "company_name", "company_domain", "budget"}


# --- grounding (no hallucination) ----------------------------------------------

def test_hallucinated_email_nulled_and_listed_missing():
    r = run_extract(lambda req: gemini_reply({**GOOD, "email": "ceo@made-up.com"}))
    assert r.extracted["email"] is None and "email" in r.extracted["missing_fields"]
    assert any(t["step"] == "grounding" for t in r.trace)


def test_hallucinated_budget_company_name_domain_nulled():
    bad = {**GOOD, "budget": "$50k", "company_name": "Globex", "company_domain": "globex.com", "contact_name": "Bob"}
    out, notes = ground(bad, RAW)
    assert out["budget"] is None and out["company_name"] is None and out["contact_name"] is None
    assert out["company_domain"] is None and len(notes) == 4
    assert out["email"] == "rohan@acmelogistics.io"


def test_missing_fields_recomputed_not_trusted():
    out, _ = ground({**GOOD, "missing_fields": ["budget"]}, RAW)  # model lied: budget IS present
    assert out["missing_fields"] == []
    out, _ = ground({**GOOD, "budget": None, "missing_fields": []}, RAW)  # model forgot to list it
    assert out["missing_fields"] == ["budget"]


def test_budget_formats_grounded():
    for stated, written in [("$8k", "budget around $8k"), ("8000", "budget $8,000"), ("$12k", "budget $12k"),
                            ("12000", "we have 12k"), ("₹5 lakh", "budget 5 lakh"), ("$2 million", "$2m")]:
        out, _ = ground({**GOOD, "budget": stated}, f"hi {written}")
        assert out["budget"] == stated, (stated, written)


def test_wrong_budget_amount_nulled():
    out, _ = ground({**GOOD, "budget": "$80k"}, "budget is $8k")
    assert out["budget"] is None


def test_domain_from_email_is_grounded_even_if_not_written_separately():
    extracted = {**GOOD, "email": "aarav@northstar.ai", "company_domain": "northstar.ai",
                 "company_name": None, "contact_name": None, "budget": None}
    out, _ = ground(extracted, "reach me at aarav@northstar.ai")
    assert out["company_domain"] == "northstar.ai"


def test_domain_with_scheme_and_www_matches_text():
    out, _ = ground({**GOOD, "company_domain": "https://www.acmelogistics.io/"}, RAW)
    assert out["company_domain"] == "https://www.acmelogistics.io/"


def test_company_name_match_ignores_case_and_punctuation():
    out, _ = ground({**GOOD, "company_name": "ACME   Logistics"}, RAW)
    assert out["company_name"] == "ACME   Logistics"


def test_input_is_truncated_before_sending():
    seen = {}

    def handler(req):
        seen["text"] = json.loads(req.content)["contents"][0]["parts"][0]["text"]
        return gemini_reply(GOOD)
    run_extract(handler, raw="x" * 50_000)
    assert len(seen["text"]) < 9000
