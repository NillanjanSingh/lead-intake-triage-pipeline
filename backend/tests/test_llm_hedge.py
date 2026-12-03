"""Racing a second model when the first is slow (Gemini's free tier often stalls instead of failing)."""
import asyncio
import json

import httpx

from app.core.config import settings
from app.services import llm
from app.services.llm import extract

RAW = ("Hey team, I'm Rohan from Acme Logistics (rohan@acmelogistics.io). Looking to automate our invoice "
       "processing ASAP. Budget around $8k, need something live next month.")
GOOD = {
    "contact_name": "Rohan", "email": "rohan@acmelogistics.io", "company_name": "Acme Logistics",
    "company_domain": "acmelogistics.io", "intent": "SALES", "urgency": "HIGH", "budget": "$8k",
    "summary": "Wants invoice automation.", "confidence_score": 0.93, "missing_fields": [],
}
SLOW, FAST = "slow-model", "fast-model"


def ok_reply() -> httpx.Response:
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(GOOD)}]}}]})


def setup_function(_):
    settings.gemini_api_key = "test-key"
    settings.gemini_model = SLOW
    settings.gemini_fallback_models = [FAST]
    settings.gemini_min_interval = 0
    llm.limiter.reset()
    llm.HEDGE_AFTER = 0.05


def teardown_function(_):
    llm.HEDGE_AFTER = 3.0


def run_with(handler):
    calls: list[str] = []

    async def wrapped(req: httpx.Request) -> httpx.Response:
        model = req.url.path.split("/models/")[1].split(":")[0]
        calls.append(model)
        return await handler(model)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wrapped)) as c:
            loop = asyncio.get_running_loop()
            t = loop.time()
            res = await extract(RAW, "email", client=c)
            return res, loop.time() - t

    res, elapsed = asyncio.run(go())
    return res, elapsed, calls


def test_fast_primary_does_not_hedge():
    async def handler(model):
        return ok_reply()

    res, _, calls = run_with(handler)
    assert not res.failed and calls == [SLOW]
    assert not any(t["step"] == "llm_hedge" for t in res.trace)


def test_slow_primary_loses_to_backup_and_does_not_wait_for_it():
    async def handler(model):
        if model == SLOW:
            await asyncio.sleep(5)  # would be a stall in production
        return ok_reply()

    res, elapsed, calls = run_with(handler)
    assert not res.failed and elapsed < 1.0
    assert calls == [SLOW, FAST]
    hedge = next(t for t in res.trace if t["step"] == "llm_hedge")
    assert hedge["winner"] == FAST and hedge["slow_model"] == SLOW


def test_slow_primary_still_wins_if_it_answers_before_backup():
    async def handler(model):
        await asyncio.sleep(0.15 if model == FAST else 0.1)
        return ok_reply()

    res, _, calls = run_with(handler)
    assert not res.failed
    assert next(t for t in res.trace if t["step"] == "llm_hedge")["winner"] == SLOW


def test_failed_leg_is_recorded_when_the_other_wins():
    async def handler(model):
        if model == SLOW:
            await asyncio.sleep(0.15)
            return httpx.Response(503, json={"error": {"message": "high demand"}})
        await asyncio.sleep(0.25)
        return ok_reply()

    res, _, _ = run_with(handler)
    assert not res.failed
    failed = [t for t in res.trace if t["step"] == "llm_attempt" and not t["ok"]]
    assert failed and failed[0]["model"] == SLOW and failed[0]["hedged"] is True and "503" in failed[0]["error"]


def test_both_legs_failing_falls_back_to_review_with_both_errors():
    async def handler(model):
        await asyncio.sleep(0.1)
        return httpx.Response(503, json={"error": {"message": "high demand"}})

    res, _, calls = run_with(handler)
    assert res.failed and res.extracted["intent"] == "UNKNOWN" and res.extracted["confidence_score"] == 0.0
    reason = next(t for t in res.trace if t["step"] == "llm_fallback")["reason"]
    assert SLOW in reason and FAST in reason


def test_single_model_never_hedges():
    settings.gemini_fallback_models = []

    async def handler(model):
        await asyncio.sleep(0.2)
        return ok_reply()

    res, _, calls = run_with(handler)
    assert not res.failed and calls == [SLOW]


def test_hedge_does_not_leave_background_tasks_running():
    async def handler(model):
        if model == SLOW:
            await asyncio.sleep(5)
        return ok_reply()

    # the real check: after extract returns, no task other than the test runner itself is alive
    async def check():
        async def wrapped(req):
            return await handler(req.url.path.split("/models/")[1].split(":")[0])
        async with httpx.AsyncClient(transport=httpx.MockTransport(wrapped)) as c:
            await extract(RAW, "email", client=c)
        return [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]

    assert asyncio.run(check()) == []
