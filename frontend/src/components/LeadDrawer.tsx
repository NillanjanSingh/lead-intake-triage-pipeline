import { useCallback, useEffect, useState } from 'react'
import { api, ApiError } from '../api'
import type { Extracted, LeadDetail } from '../types'
import StatusBadge from './StatusBadge'

const TEXT_FIELDS: { key: keyof Extracted; label: string }[] = [
  { key: 'contact_name', label: 'Contact name' },
  { key: 'email', label: 'Email' },
  { key: 'company_name', label: 'Company' },
  { key: 'company_domain', label: 'Company domain' },
  { key: 'budget', label: 'Budget' },
]
const INTENTS = ['SALES', 'PARTNERSHIP', 'SUPPORT', 'SPAM', 'UNKNOWN']
const URGENCIES = ['HIGH', 'MEDIUM', 'LOW']

type Form = Record<string, string>

function toForm(ex: Extracted | null): Form {
  const f: Form = {}
  for (const k of [...TEXT_FIELDS.map((x) => x.key), 'intent', 'urgency', 'summary', 'confidence_score'] as const) {
    const v = ex?.[k as keyof Extracted]
    f[k] = v == null ? '' : String(v)
  }
  return f
}

/** Only fields the reviewer actually changed are sent, so the audit trace shows a clean from/to diff. */
function diffEdits(before: Form, after: Form): Record<string, unknown> {
  const edits: Record<string, unknown> = {}
  for (const k of Object.keys(after)) {
    if (after[k] === before[k]) continue
    if (k === 'confidence_score') edits[k] = after[k] === '' ? null : Number(after[k])
    else edits[k] = after[k].trim() === '' ? null : after[k].trim()
  }
  return edits
}

function fmt(v: unknown): string {
  if (v == null) return 'empty'
  return typeof v === 'object' ? JSON.stringify(v) : String(v)
}

function EventRow({ step, detail, at }: { step: string; detail: Record<string, unknown> | null; at: string }) {
  const entries = Object.entries(detail ?? {})
  return (
    <li>
      <div><strong>{step.replace(/_/g, ' ')}</strong> <span className="muted small">{new Date(at).toLocaleTimeString()}</span></div>
      {entries.length > 0 && (
        <dl className="detail">
          {entries.map(([k, v]) => (
            <div key={k}>
              <dt>{k}</dt>
              <dd>{k === 'changes' && v && typeof v === 'object'
                ? Object.entries(v as Record<string, { from: unknown; to: unknown }>).map(([f, c]) => (
                    <div key={f}>{f}: {fmt(c.from)} → {fmt(c.to)}</div>))
                : fmt(v)}</dd>
            </div>
          ))}
        </dl>
      )}
    </li>
  )
}

export default function LeadDrawer({ id, onClose, onChanged }: { id: string; onClose: () => void; onChanged: () => void }) {
  const [lead, setLead] = useState<LeadDetail | null>(null)
  const [form, setForm] = useState<Form>({})
  const [error, setError] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [reason, setReason] = useState('')

  const load = useCallback(async () => {
    try {
      const d = await api.getLead(id)
      setLead(d)
      setForm(toForm(d.extracted))
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Could not load the lead.')
    }
  }, [id])

  useEffect(() => { setLead(null); setError(null); setNote(null); load() }, [load])
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  async function act(fn: () => Promise<unknown>, done: string) {
    setBusy(true); setError(null); setNote(null)
    try {
      await fn()
      await load()
      onChanged()
      setNote(done)
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Action failed.')
    } finally {
      setBusy(false)
    }
  }

  const reviewable = lead?.status === 'NEEDS_REVIEW'
  const deliverable = lead?.status === 'AUTO_QUALIFIED' || lead?.status === 'APPROVED'
  const set = (k: string, v: string) => setForm((f) => ({ ...f, [k]: v }))

  return (
    <>
      <div className="backdrop" onClick={onClose} />
      <aside className="drawer" role="dialog" aria-label="Lead details">
        <header>
          <h2>Lead {lead ? <StatusBadge status={lead.status} /> : null}</h2>
          <button onClick={onClose} aria-label="Close">✕</button>
        </header>
        {error && <p className="error" role="alert">{error}</p>}
        {note && <p className="ok" role="status">{note}</p>}
        {!lead ? (!error && <p className="muted">Loading…</p>) : (
          <>
            <p className="muted small">{lead.source} · {new Date(lead.created_at).toLocaleString()} · <code>{lead.lead_id.slice(0, 8)}</code></p>
            <p><strong>Routing:</strong> {lead.routing_reason}</p>

            <h3>Original message</h3>
            <pre className="raw">{lead.raw_text}</pre>

            <h3>Extracted fields {reviewable && <span className="muted small">(editable)</span>}</h3>
            <div className="grid">
              {TEXT_FIELDS.map((f) => (
                <label key={f.key}>{f.label}
                  <input value={form[f.key] ?? ''} disabled={!reviewable} onChange={(e) => set(f.key, e.target.value)} />
                </label>
              ))}
              <label>Intent
                <select value={form.intent} disabled={!reviewable} onChange={(e) => set('intent', e.target.value)}>
                  <option value="" />{INTENTS.map((i) => <option key={i}>{i}</option>)}
                </select>
              </label>
              <label>Urgency
                <select value={form.urgency} disabled={!reviewable} onChange={(e) => set('urgency', e.target.value)}>
                  <option value="" />{URGENCIES.map((i) => <option key={i}>{i}</option>)}
                </select>
              </label>
              <label>Confidence (0–1)
                <input type="number" min="0" max="1" step="0.05" value={form.confidence_score}
                  disabled={!reviewable} onChange={(e) => set('confidence_score', e.target.value)} />
              </label>
              <label className="full">Summary
                <textarea rows={2} value={form.summary} disabled={!reviewable} onChange={(e) => set('summary', e.target.value)} />
              </label>
            </div>
            {lead.extracted && lead.extracted.missing_fields.length > 0 && (
              <p className="small muted">Missing: {lead.extracted.missing_fields.join(', ')}</p>
            )}

            {lead.enrichment && (
              <>
                <h3>Verification</h3>
                <ul className="checks">
                  <li>Email domain: {lead.enrichment.domain_valid ? '✓ can receive mail' : '✗ not verified'}</li>
                  <li>Email type: {lead.enrichment.is_free_email ? 'free provider' : 'business address'}</li>
                  <li>Website: {lead.enrichment.website_live ? `✓ live (${lead.enrichment.website_status_code}${lead.enrichment.website_title ? ` · ${lead.enrichment.website_title}` : ''})` : '✗ not reachable'}</li>
                  {lead.enrichment.enrichment_errors.map((e) => <li key={e} className="muted">{e}</li>)}
                </ul>
              </>
            )}

            {reviewable && (
              <div className="actions">
                <button className="primary" disabled={busy}
                  onClick={() => act(() => api.approve(id, diffEdits(toForm(lead.extracted), form)), 'Approved.')}>
                  Approve{Object.keys(diffEdits(toForm(lead.extracted), form)).length ? ' with edits' : ''}
                </button>
                <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Reject reason (optional)" />
                <button className="danger" disabled={busy} onClick={() => act(() => api.reject(id, reason), 'Rejected.')}>Reject</button>
              </div>
            )}

            <h3>Webhook deliveries</h3>
            {lead.webhook_deliveries.length === 0 ? <p className="muted small">None yet.</p> : (
              <ul className="deliveries">
                {lead.webhook_deliveries.map((d) => (
                  <li key={d.attempt + d.created_at} className={d.ok ? 'ok' : 'error'}>
                    #{d.attempt} {d.ok ? `delivered (${d.status_code})` : `failed: ${d.error}`} → {d.destination}
                  </li>
                ))}
              </ul>
            )}
            {deliverable && (
              <button disabled={busy}
                onClick={() => act(() => api.retryWebhook(id), 'Webhook attempt finished; see deliveries above.')}>
                {lead.webhook_deliveries.length ? 'Retry webhook' : 'Send webhook'}
              </button>
            )}

            <h3>Audit trace</h3>
            <ol className="trace">
              {lead.events.map((e, i) => <EventRow key={i} step={e.step} detail={e.detail} at={e.created_at} />)}
            </ol>
          </>
        )}
      </aside>
    </>
  )
}
