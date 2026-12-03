# DECISIONS

## Architecture

Vite (React) dashboard -> FastAPI backend -> hosted PostgreSQL on Neon. Form, CSV and webhook all call one shared `ingest_lead()` pipeline: validate -> dedup -> LLM extract -> enrich -> triage -> persist -> outbound webhook.

## 1. Batch CSV concurrency & rate limits

`asyncio.Semaphore(3)` with a 350ms stagger between workers keeps us under Gemini/Groq free-tier RPM limits. Each row runs in its own try/except, so malformed rows fail individually without aborting the batch. Per-row status is reported to the UI.

## 2. Deduplication

SHA-256 of normalized `source + ":" + raw_text.strip().lower()` (or `external_id` when provided), enforced by a UNIQUE index in PostgreSQL. A duplicate returns the existing lead with `duplicate: true` (HTTP 200), with no LLM calls and no outbound webhook. Simultaneous inserts are handled by catching `IntegrityError` and re-reading.

## 3. LLM reliability

Force JSON output, validate with Pydantic, and make one repair retry that feeds the validation error back to the model. Timeout is 8s (`httpx` timeout). If the retry fails, fall back to `NEEDS_REVIEW` / `UNKNOWN` / confidence 0 and log the raw parser error in the trace. A grounding check nulls any email/budget/company not present in the raw text and lists it in `missing_fields`.

## 4. API security & SSRF hardening

LLM keys live only in backend env vars; the Vite bundle never sees them. `/api/ingest` payloads are validated with Pydantic (400 JSON errors). Before the 5s company-site fetch: allow only http/https, resolve the host (`getaddrinfo`), and block 127/8, 10/8, 172.16/12, 192.168/16, 169.254/16, `::1`, IPv6 ULA/link-local and IPv4-mapped IPv6 via `ipaddress`. Redirects are followed manually and re-validated per hop; response size is capped.
