# DECISIONS

## Architecture
React/Vite dashboard (Netlify) → FastAPI (Render) → PostgreSQL; Gemini for extraction. The form, CSV upload and `POST /api/ingest` share one `ingest_lead()` pipeline: validate → dedup → LLM extract → live DNS/HTTP enrichment → deterministic triage → persist with audit events → webhook. The LLM only extracts; status comes from plain code, and an extraction failure always means `NEEDS_REVIEW`, never `REJECTED`.

## 1. Batch CSV concurrency & rate limits
Three rows run at once (`Semaphore(3)`), starts spaced 350 ms apart. A shared LLM limiter spaces calls and pauses a model after a 429. Each row has its own try/except and 90 s timeout, so a bad row fails alone, and the UI polls per-row status with the reason. Limits: 1 MB, 100 rows, 2 active batches. Progress is kept in memory (leads are in Postgres).

## 2. Deduplication
SHA-256 of normalized source + text (NFKC, lowercase, collapsed whitespace), or source + `external_id`, under a UNIQUE index. The row is claimed first (inserted PENDING) before any LLM call, so concurrent duplicates cannot burn quota; the loser waits up to 35 s for the original, and returns its final result with `duplicate: true` (202 if still running). Duplicates send no second webhook, and a claim abandoned for 2 minutes is reclaimed. If the original ended as a failed extraction, a resend after 30 s re-runs it (one winner, atomically), so an LLM outage does not stick to a lead.

## 3. LLM reliability
JSON mode plus a response schema; every response is Pydantic-validated. One repair retry feeds the error back; each attempt has an 8 s timeout, and three Gemini models are tried on 429/5xx/timeout. A call still silent after 3 s is raced against a second model, and the first valid answer wins. If all fail, the lead is kept as `NEEDS_REVIEW`/`UNKNOWN`/0.0 with every attempt in the trace. A grounding check nulls any value not present in the raw text and recomputes `missing_fields` in code. Live, Gemini's free tier stalled and returned 503s; failed leads were kept, never lost.

## 4. API security & input hardening
Keys live only in server env vars; the bundle has just the API URL. Input is hand-validated (types, 20,000-char cap) with clean JSON 400/413 errors; CSV exports neutralise formula injection. Before any fetch: http/https on ports 80/443 only, and every resolved address must be public (private, loopback and link-local blocked). Redirects are re-validated per hop, with size and time caps. Webhook URLs are secrets: returned masked, re-checked at send time.

## Real bugs I hit and fixed
- **A working website marked as dead.** Sample 1's company, `freightpulse.com`, is a parked domain: opening it forwards you to another server, and that server cuts the connection. My check reported "website down", so a genuine lead lost its proof of being real. Fix: a redirect answer means the site exists, so it counts as live (with a note), and "domain does not exist" is reported separately.
- **Gemini models vanishing and freezing.** Two models I began with were retired (404), and an optional "thinking" setting made some models hang. I removed the setting, added fallback models, skip a 404 model for the rest of the run, and pause a model after a 429.
- **Crash inside the error handler.** It read the lead's id after the transaction was rolled back. It now reads the id first, so the lead is always kept and sent to review.

## With two more weeks
1. **Auth and rate limits** on the open ingest/settings endpoints (anyone can repoint the webhook).
2. **Durable queue** for batches and automatic webhook retries (manual today).
3. **Second LLM provider** (e.g. Groq) so one vendor's outage cannot degrade extraction.
4. **Pin the resolved IP when connecting**, closing the DNS-rebinding gap.
5. **Latency:** listing takes ~2.6 s cross-region; merge queries, cache, add migrations.
