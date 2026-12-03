import { useEffect, useRef, useState } from 'react'
import { api, ApiError } from '../api'
import type { Batch } from '../types'
import StatusBadge from './StatusBadge'

export default function CsvUpload({ onProgress }: { onProgress: () => void }) {
  const [batch, setBatch] = useState<Batch | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const input = useRef<HTMLInputElement>(null)
  const batchId = batch?.batch_id
  const running = batch?.status === 'running'

  useEffect(() => {
    if (!batchId || !running) return
    let stop = false
    const tick = async () => {
      try {
        const b = await api.getBatch(batchId)
        if (stop) return
        setBatch(b)
        onProgress()
      } catch (err) {
        if (!stop) setError(err instanceof ApiError ? err.message : 'Lost contact with the server.')
      }
    }
    const id = setInterval(tick, 2000)
    return () => { stop = true; clearInterval(id) }
  }, [batchId, running, onProgress])

  async function upload(file: File) {
    setBusy(true)
    setError(null)
    setBatch(null)
    try {
      setBatch(await api.uploadCsv(file))
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Upload failed.')
    } finally {
      setBusy(false)
      if (input.current) input.current.value = ''
    }
  }

  const pct = batch && batch.total ? Math.round((batch.finished / batch.total) * 100) : 0

  return (
    <section className="card">
      <h2>Bulk upload (CSV)</h2>
      <p className="muted small">Columns: <code>source</code>, <code>raw_text</code>, optional <code>external_id</code>. Max 100 rows.</p>
      <input ref={input} type="file" accept=".csv,text/csv" disabled={busy || running}
        onChange={(e) => e.target.files?.[0] && upload(e.target.files[0])} />
      {error && <p className="error" role="alert">{error}</p>}
      {batch && (
        <div className="batch">
          <div className="progress" aria-label="Batch progress"><div style={{ width: `${pct}%` }} /></div>
          <p className="small">
            {batch.finished}/{batch.total} rows · {batch.succeeded} ok · {batch.failed} failed · {batch.duplicates} duplicates
            {batch.status === 'running' ? ' — processing…' : ' — done'}
          </p>
          {batch.rows && (
            <ul className="rows">
              {batch.rows.map((r) => (
                <li key={r.row}>
                  <span className="muted">#{r.row}</span>{' '}
                  {r.status === 'failed' ? <span className="error">failed: {r.error}</span>
                    : r.lead_status ? <StatusBadge status={r.lead_status} />
                    : <span className="muted">{r.status}…</span>}
                  {r.duplicate && <span className="muted"> duplicate</span>}
                  <span className="preview"> {r.preview}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  )
}
