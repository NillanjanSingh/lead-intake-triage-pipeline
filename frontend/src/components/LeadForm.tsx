import { useState } from 'react'
import { api, ApiError } from '../api'
import type { IngestResult, Source } from '../types'
import StatusBadge from './StatusBadge'

const PRESETS: { label: string; source: Source; text: string }[] = [
  {
    label: 'Neha / FreightPulse',
    source: 'email',
    text: "fwd: hi!! got your contact from a friend. we run a 40-person logistics startup called FreightPulse (freightpulse.com) and our ops team is drowning in manual whatsapp orders. can we hop on a call this week? need to fix this before Q1. - Neha, neha@freightpulse.com",
  },
  {
    label: 'Rahul / Gmail',
    source: 'form',
    text: 'hey do u guys build custom ai agents? we might need one for our clinic soon, let me know pricing. reach me at doc.rahul99@gmail.com',
  },
  {
    label: 'Aarav / Northstar',
    source: 'email',
    text: "Hi, I'm Aarav from Northstar Robotics (northstar.ai). Need a custom workflow integration by next month, budget $12k. Reach me at aarav@northstar.ai",
  },
  { label: 'Spam', source: 'form', text: 'BUY CHEAP FOLLOWERS NOW CLICK HERE!!!' },
]

export default function LeadForm({ onDone }: { onDone: () => void }) {
  const [source, setSource] = useState<Source>('email')
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<IngestResult | null>(null)

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError(null)
    setResult(null)
    try {
      setResult(await api.ingest(source, text))
      onDone()
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Something went wrong.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="card">
      <h2>Submit a lead</h2>
      <div className="chips" aria-label="Sample leads">
        {PRESETS.map((p) => (
          <button key={p.label} type="button" className="chip" onClick={() => { setSource(p.source); setText(p.text) }}>
            {p.label}
          </button>
        ))}
      </div>
      <form onSubmit={submit}>
        <label>
          Source
          <select value={source} onChange={(e) => setSource(e.target.value as Source)}>
            <option value="email">Email</option>
            <option value="form">Web form</option>
            <option value="dm">DM</option>
            <option value="transcript">Call transcript</option>
          </select>
        </label>
        <label>
          Message
          <textarea rows={6} value={text} onChange={(e) => setText(e.target.value)} placeholder="Paste the raw, messy lead text…" />
        </label>
        <button className="primary" disabled={busy || !text.trim()}>
          {busy ? 'Processing… (5–20s)' : 'Submit lead'}
        </button>
      </form>
      {error && <p className="error" role="alert">{error}</p>}
      {result && (
        <div className="result" role="status">
          <StatusBadge status={result.status} />{' '}
          {result.duplicate && <span className="muted">(duplicate of an existing lead)</span>}
          <p>{result.routing_reason}</p>
        </div>
      )}
    </section>
  )
}
