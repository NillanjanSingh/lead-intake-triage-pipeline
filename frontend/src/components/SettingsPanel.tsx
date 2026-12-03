import { useEffect, useState } from 'react'
import { api, ApiError } from '../api'
import type { SettingsView } from '../types'

export default function SettingsPanel() {
  const [view, setView] = useState<SettingsView | null>(null)
  const [url, setUrl] = useState('')
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)

  useEffect(() => { api.getSettings().then(setView).catch(() => undefined) }, [])

  async function save(value: string | null) {
    setMsg(null)
    try {
      setView(await api.saveSettings(value))
      setUrl('')
      setMsg({ ok: true, text: value ? 'Webhook saved.' : 'Webhook cleared.' })
    } catch (err) {
      setMsg({ ok: false, text: err instanceof ApiError ? err.message : 'Could not save.' })
    }
  }

  return (
    <section className="card">
      <h2>Outbound webhook</h2>
      <p className="muted small">
        Auto-qualified and approved leads are POSTed here as JSON.{' '}
        {view?.webhook_configured ? <>Current: <code>{view.webhook_url_masked}</code></> : 'Not configured.'}
      </p>
      <form onSubmit={(e) => { e.preventDefault(); save(url.trim()) }} className="inline">
        <input type="url" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://webhook.site/…" />
        <button className="primary" disabled={!url.trim()}>Save</button>
        {view?.webhook_configured && <button type="button" onClick={() => save(null)}>Clear</button>}
      </form>
      {msg && <p className={msg.ok ? 'ok small' : 'error small'} role="status">{msg.text}</p>}
    </section>
  )
}
