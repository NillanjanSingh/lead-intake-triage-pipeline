import asyncio
import json
import time

import httpx
import pytest

from app.core.config import settings
from app.services import llm
from app.services.llm import LLMCallError, RateLimiter, extract

RAW = "Hi, I'm Aarav from Northstar Robotics (northstar.ai). Budget $12k. aarav@northstar.ai"
GOOD = {"contact_name": "Aarav", "email": "aarav@northstar.ai", "company_name": "Northstar Robotics",
        "company_domain": "northstar.ai", "intent": "SALES", "urgency": "MEDIUM", "budget": "$12k",
        "summary": "s", "confidence_score": 0.9, "missing_fields": []}
_real_sleep = asyncio.sleep


async def _no_sleep(_s):
    await _real_sleep(0)


_ORIGINAL = (settings.gemini_api_key, settings.gemini_model, settings.gemini_fallback_models, settings.gemini_min_interval)


def teardown_function(_):
    (settings.gemini_api_key, settings.gemini_model,
     settings.gemini_fallback_models, settings.gemini_min_interval) = _ORIGINAL
    llm.limiter.reset()


def setup_function(_):
    settings.gemini_api_key = "k"
    settings.gemini_model = "primary"
    settings.gemini_fallback_models = ["backup"]
    settings.gemini_min_interval = 0
    llm.limiter.reset()


def ok():
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(GOOD)}]}}]})


def model_of(req):
    return req.url.path.split("/models/")[1].split(":")[0]


def run_extract(handler):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await extract(RAW, "email", client=c)
    return asyncio.run(go())


def run_many(handler, n):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return [await extract(RAW, "email", client=c) for _ in range(n)]
    return asyncio.run(go())


# --- model fallback ---------------------------------------------------------------

def test_429_on_primary_switches_to_fallback_model_immediately():
    seen = []

    def handler(req):
        seen.append(model_of(req))
        return httpx.Response(429, text="quota") if model_of(req) == "primary" else ok()
    r = run_extract(handler)
    assert not r.failed and seen == ["primary", "backup"]
    assert [t["model"] for t in r.trace if t["step"] == "llm_attempt"] == ["primary", "backup"]


def test_cooled_down_model_is_skipped_by_later_calls():
    seen = []

    def handler(req):
        seen.append(model_of(req))
        return httpx.Response(429, text="quota") if model_of(req) == "primary" else ok()
    run_many(handler, 3)
    assert seen == ["primary", "backup", "backup", "backup"]  # primary only hit once, then steered away


def test_404_retired_model_is_never_called_again():
    seen = []

    def handler(req):
        seen.append(model_of(req))
        return httpx.Response(404, text="retired") if model_of(req) == "primary" else ok()
    results = run_many(handler, 3)
    assert all(not r.failed for r in results) and seen.count("primary") == 1


def test_404_without_any_alternative_is_not_retried():
    settings.gemini_fallback_models = []
    calls = []
    r = run_extract(lambda req: calls.append(1) or httpx.Response(404, text="retired"))
    assert r.failed and len(calls) == 1


def test_timeout_or_503_on_primary_falls_back_to_other_model():
    for failure in (lambda: (_ for _ in ()).throw(httpx.ReadTimeout("slow")), lambda: httpx.Response(503, text="busy")):
        llm.limiter.reset()
        seen = []

        def handler(req, failure=failure):
            seen.append(model_of(req))
            if model_of(req) == "primary":
                return failure()
            return ok()
        assert not run_extract(handler).failed and seen == ["primary", "backup"]


def test_all_models_rate_limited_ends_in_fallback_not_a_crash():
    r = run_extract(lambda req: httpx.Response(429, text="quota"))
    assert r.failed and r.extracted["intent"] == "UNKNOWN"


def test_bad_key_is_not_retried_on_other_models():
    calls = []
    r = run_extract(lambda req: calls.append(1) or httpx.Response(403, text="bad key"))
    assert r.failed and len(calls) == 1


def test_fallback_model_same_as_primary_is_deduplicated():
    settings.gemini_fallback_models = ["primary", "backup"]
    seen = []

    def handler(req):
        seen.append(model_of(req))
        return httpx.Response(429, text="q") if model_of(req) == "primary" else ok()
    run_extract(handler)
    assert seen == ["primary", "backup"]


# --- cooldown parsing ----------------------------------------------------------------

def test_retry_after_header_and_body_hint_are_honoured():
    async def go():
        llm.limiter.reset()
        r = httpx.Response(429, headers={"retry-after": "7"}, text="x")
        assert llm._retry_delay(r) == 7.0
        r = httpx.Response(429, text='{"error": {"details": [{"retryDelay": "21s"}]}}')
        assert llm._retry_delay(r) == 21.0
        assert llm._retry_delay(httpx.Response(429, text="nothing")) == llm.DEFAULT_COOLDOWN
    asyncio.run(go())


def test_cooldown_is_capped():
    async def go():
        lim = RateLimiter()
        lim.cool_down("m", 10_000)
        assert lim.cooldown["m"] - asyncio.get_running_loop().time() <= llm.MAX_COOLDOWN + 1
    asyncio.run(go())


def test_single_model_waits_out_a_short_cooldown_then_retries(monkeypatch):
    monkeypatch.setattr(llm.asyncio, "sleep", _no_sleep)
    settings.gemini_fallback_models = []
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": "5"}, text="q") if len(calls) == 1 else ok()
    assert not run_extract(handler).failed and len(calls) == 2


def test_cooldown_longer_than_the_cap_fails_fast_to_review_instead_of_queueing():
    settings.gemini_fallback_models = []
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": "55"}, text="q")
    r = run_extract(handler)
    assert r.failed and len(calls) == 1  # second attempt refused by the limiter (would wait 55s)
    assert "rate limited" in r.trace[1]["error"]


# --- pacing ------------------------------------------------------------------------------

def test_calls_are_spaced_by_min_interval_even_when_fired_together():
    settings.gemini_min_interval = 0.05
    stamps = []

    def handler(req):
        stamps.append(time.monotonic())
        return ok()

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            await asyncio.gather(*[extract(RAW, "email", client=c) for _ in range(6)])
    asyncio.run(go())
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert len(stamps) == 6 and min(gaps) >= 0.04  # 50ms spacing, small timer jitter allowed
    assert stamps[-1] - stamps[0] >= 0.2


def test_pick_model_prefers_ready_over_cooling_and_avoids_failed():
    async def go():
        lim = RateLimiter()
        models = ["a", "b", "c"]
        assert lim.pick_model(models) == "a"
        lim.cool_down("a", 20)
        assert lim.pick_model(models) == "b"
        assert lim.pick_model(models, avoid={"b"}) == "c"
        lim.cool_down("b", 10)
        lim.cool_down("c", 30)
        assert lim.pick_model(models) == "b"  # all cooling: the one that recovers soonest
        lim.dead.add("b")
        assert lim.pick_model(models) == "a"
        lim.dead.update({"a", "c"})
        assert lim.pick_model(models) in models  # everything dead: still returns something
    asyncio.run(go())


def test_acquire_refuses_when_model_cooldown_exceeds_cap():
    async def go():
        lim = RateLimiter()
        lim.cool_down("m", 50)
        with pytest.raises(LLMCallError) as e:
            await lim.acquire("m")
        assert not e.value.retryable and e.value.kind == "quota"
    asyncio.run(go())
