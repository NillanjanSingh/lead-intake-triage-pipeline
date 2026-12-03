# Lead Intake & Triage Pipeline

Turns messy inbound leads (pasted text, CSV files, or a webhook) into structured, verified and routed records, with a human review queue and an outbound webhook. No login: the dashboard and the API are open.

- **Live app:** https://lead-intake-triage-pipeline.netlify.app/
- **Live API:** https://lead-triage-api-l49h.onrender.com (interactive docs at `/docs`)
- **Design decisions:** [DECISIONS.md](DECISIONS.md)

> The API runs on a free Render instance that sleeps when idle, so the first request after a quiet period can take 30–60 s. The dashboard shows a "waking up" banner while this happens. A lead takes roughly 5–20 s to process (LLM call plus live DNS/HTTP checks).

## Try it with curl

```bash
curl -X POST https://lead-triage-api-l49h.onrender.com/api/ingest \
  -H "Content-Type: application/json" \
  -d '{"source":"email","raw_text":"Hi, I'\''m Aarav from Northstar Robotics (northstar.ai). Need a custom workflow integration by next month, budget $12k. Reach me at aarav@northstar.ai"}'
```

Returns `201` with the lead. This sample is normally `AUTO_QUALIFIED` (abridged example; exact wording and some values vary):

```json
{
  "lead_id": "…",
  "status": "AUTO_QUALIFIED",
  "duplicate": false,
  "extracted": { "contact_name": "Aarav", "email": "aarav@northstar.ai", "company_name": "Northstar Robotics",
                 "company_domain": "northstar.ai", "intent": "SALES", "urgency": "…", "budget": "$12k",
                 "summary": "…", "confidence_score": 1.0, "missing_fields": [] },
  "enrichment": { "domain_valid": true, "is_free_email": false, "website_live": true,
                  "website_status_code": 200, "website_title": "…", "enrichment_errors": [] },
  "routing_reason": "SALES intent, confidence 1.00, business email with valid domain."
}
```

Sending the same lead again returns `200` with `"duplicate": true` and the original result, with no new LLM call or webhook. Change the text slightly to create a new lead.

Bad input returns `400` with a clear JSON error (not `422`):

```bash
curl -X POST https://lead-triage-api-l49h.onrender.com/api/ingest -H "Content-Type: application/json" -d '{"source":"email"}'
# {"error":"invalid_input","message":"raw_text is required and must be a string","field":"raw_text"}
```

`source` is one of `email`, `form`, `dm`, `transcript`; `raw_text` is up to 20,000 characters; an optional `external_id` is also accepted.

## How a lead is routed

| Status | Condition (decided in code, never by the LLM) |
|---|---|
| `REJECTED` | Intent is `SPAM`, or intent `UNKNOWN` with no email and no company |
| `AUTO_QUALIFIED` | Intent `SALES` or `PARTNERSHIP`, confidence ≥ 0.75, an email present, and a valid non-free business email domain **or** a live company website |
| `NEEDS_REVIEW` | Everything else: low confidence, no contact info, free email providers, `SUPPORT`, failed enrichment, or an LLM failure |

A reviewer can open any lead, edit its fields, and **Approve** (status `APPROVED`, webhook fires) or **Reject**. Every step (input, LLM attempts, extraction, enrichment, routing, edits, webhook responses) is recorded in the lead's audit trace.

### Sample inputs and what to expect

| Input | Result |
|---|---|
| Neha / FreightPulse (task sample 1) | `AUTO_QUALIFIED` |
| `doc.rahul99@gmail.com` (task sample 2) | `NEEDS_REVIEW`: free email, no company website |
| Aarav / Northstar (CSV row 1) | `AUTO_QUALIFIED` |
| "BUY CHEAP FOLLOWERS…" | `REJECTED` (spam) |
| Billing bug, no email | `NEEDS_REVIEW` (`SUPPORT`) |
| Rohan / Acme Logistics (the request example in the task) | `NEEDS_REVIEW`: `acmelogistics.io` does not exist (NXDOMAIN), so the domain cannot be verified. This is the intended behaviour for a failed lookup. |

If the Gemini free tier is overloaded, a lead is not lost: it is saved as `NEEDS_REVIEW` with confidence 0 and the trace shows the provider error. A slow model is raced against a backup model, and re-sending the same text after about 30 seconds re-runs a failed extraction on the same lead.

## API

| Method and path | Purpose |
|---|---|
| `POST /api/ingest` | Ingest one lead (201 new, 200 duplicate, 202 duplicate still processing, 400 invalid, 413 too large) |
| `POST /api/batches` | Upload a CSV (multipart field `file`, or a raw `text/csv` body). Columns: `source`, `raw_text`, optional `external_id`. Max 1 MB / 100 rows. Returns `202` with a `poll_url` |
| `GET /api/batches/{id}` | Batch progress and per-row status |
| `GET /api/leads?status=ALL\|AUTO_QUALIFIED\|NEEDS_REVIEW\|APPROVED\|REJECTED` | Filtered list with counts |
| `GET /api/leads/export.csv?status=…` | CSV export of the filtered view |
| `GET /api/leads/{id}` | Full lead with audit trace and webhook deliveries |
| `POST /api/leads/{id}/approve` | Body `{"edits": {...}}` (optional). Only `NEEDS_REVIEW` leads |
| `POST /api/leads/{id}/reject` | Body `{"reason": "..."}` (optional) |
| `POST /api/leads/{id}/webhook/retry` | Retry the outbound webhook |
| `GET` / `PUT /api/settings` | Read or set the outbound webhook URL (`{"webhook_url": "https://…"}`) |
| `GET /health` | Health check |

All errors use one shape: `{"error": "...", "message": "...", "field": "..."}`.

### Outbound webhook
Set a destination URL in the dashboard (e.g. a webhook.site, Slack or Discord URL). Every lead that becomes `AUTO_QUALIFIED` or `APPROVED` is POSTed as JSON: the same fields as the ingest response plus `event`, `source`, `created_at`, `sent_at`, and `text`/`content` summary lines for Slack/Discord. Each attempt (status or error) is logged in the lead's trace, and failed deliveries can be retried with the **Retry webhook** button. The URL is masked when read back, and destinations resolving to private addresses are refused.

## Architecture

```
React + Vite (Netlify) ──HTTPS──▶ FastAPI (Render) ──▶ PostgreSQL (leads, events, webhook_deliveries, settings)
                                      │
   form / CSV / POST /api/ingest ─▶ ingest_lead():
      validate → dedup (content hash, claim-first) → Gemini extraction (schema + Pydantic + grounding)
      → live enrichment (MX/A lookup, free-provider check, SSRF-guarded website fetch)
      → deterministic triage → persist + audit events → outbound webhook
```

```
backend/app/   api/ (routes)  services/ (pipeline, llm, enrichment, ssrf, dedup, webhook, csv_batch)
               triage/ (rules)  db/ (models)  core/ (config)  models/ (schemas)
backend/tests/ 324 tests
frontend/src/  App.tsx  api.ts  components/ (form, table, drawer, CSV upload, settings)
render.yaml    Render blueprint for the backend
```

## Run locally

Requirements: Python 3.14 (what it is developed and deployed on), Node 22, a PostgreSQL database URL, and a Gemini API key.

```bash
# backend
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # fill in DATABASE_URL and GEMINI_API_KEY
uvicorn app.main:app --reload --port 8000

# frontend (second terminal)
cd frontend
npm install
cp .env.example .env        # VITE_API_URL=http://localhost:8000
npm run dev                 # http://localhost:5173
```

Tables are created automatically at startup. Run the tests with `cd backend && DATABASE_URL=postgresql://u:p@localhost/x pytest`. They use fakes for the LLM, network and database, so the URL is only a placeholder and no keys are needed.

### Configuration (`backend/.env`)

| Variable | Meaning |
|---|---|
| `DATABASE_URL` | PostgreSQL URL (a `postgresql://…?sslmode=require` URL is converted automatically) |
| `GEMINI_API_KEY` | Gemini key. Server-side only; never in the frontend bundle |
| `GEMINI_MODEL`, `GEMINI_FALLBACK_MODELS` | Primary model and comma-separated fallbacks |
| `GEMINI_MIN_INTERVAL` | Minimum seconds between LLM calls (default 0.35) |
| `FRONTEND_ORIGIN` | Allowed CORS origin(s), comma-separated |
| `FRONTEND_ORIGIN_REGEX` | Optional regex for preview deployments |

`.env` files are git-ignored; only `.env.example` files are committed.

## Deployment

- **Backend (Render):** web service from `render.yaml` (root `backend`, health check `/health`). Set `DATABASE_URL`, `GEMINI_API_KEY` and `FRONTEND_ORIGIN` in the dashboard.
- **Frontend (Netlify):** base directory `frontend`, build `npm run build`, publish `dist`, environment variable `VITE_API_URL` set to the API URL (it is read at build time).
