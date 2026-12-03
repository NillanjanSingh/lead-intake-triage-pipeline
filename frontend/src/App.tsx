import { useCallback, useEffect, useRef, useState } from 'react'
import { api, onWaking } from './api'
import type { Filter, LeadList } from './types'
import LeadForm from './components/LeadForm'
import LeadTable from './components/LeadTable'
import LeadDrawer from './components/LeadDrawer'
import CsvUpload from './components/CsvUpload'
import SettingsPanel from './components/SettingsPanel'
import ThemeToggle from './components/ThemeToggle'

const EMPTY: LeadList = {
  leads: [],
  counts: { ALL: 0, PENDING: 0, AUTO_QUALIFIED: 0, NEEDS_REVIEW: 0, APPROVED: 0, REJECTED: 0 },
  filter: 'ALL',
}

const STATS: { id: Filter; label: string }[] = [
  { id: 'ALL', label: 'Total leads' },
  { id: 'AUTO_QUALIFIED', label: 'Auto-qualified' },
  { id: 'NEEDS_REVIEW', label: 'Needs review' },
  { id: 'APPROVED', label: 'Approved' },
  { id: 'REJECTED', label: 'Rejected' },
]

export default function App() {
  const [filter, setFilter] = useState<Filter>('ALL')
  const [data, setData] = useState<LeadList>(EMPTY)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [openId, setOpenId] = useState<string | null>(null)
  const [waking, setWaking] = useState(false)
  const filterRef = useRef(filter)
  filterRef.current = filter

  useEffect(() => onWaking(setWaking), [])

  const refresh = useCallback(async () => {
    const wanted = filterRef.current
    try {
      const d = await api.listLeads(wanted)
      if (filterRef.current === wanted) setData(d) // ignore a stale answer after the tab changed
      setLoadError(null)
    } catch (e) {
      setLoadError(e instanceof Error ? e.message : 'Could not load leads.')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { setLoading(true); refresh() }, [filter, refresh])
  useEffect(() => {
    const id = setInterval(() => document.visibilityState === 'visible' && refresh(), 15000)
    return () => clearInterval(id)
  }, [refresh])

  return (
    <>
      <header className="top">
        <div className="brand">
          <span className="logo" aria-hidden="true">⌁</span>
          <div>
            <h1>Lead Triage</h1>
            <span className="muted small">Messy inbound → structured, verified, routed</span>
          </div>
        </div>
        <ThemeToggle />
      </header>
      {waking && (
        <div className="banner" role="status">
          Waking up the server… the free instance sleeps when idle, so the first request can take up to a minute.
        </div>
      )}
      {loadError && !waking && <div className="banner warn" role="alert">{loadError}</div>}
      <section className="stats" aria-label="Lead totals">
        {STATS.map((t) => (
          <button key={t.id} className={`stat stat-${t.id}${filter === t.id ? ' active' : ''}`} onClick={() => setFilter(t.id)}>
            <span className="stat-n">{data.counts[t.id] ?? 0}</span>
            <span className="stat-l">{t.label}</span>
          </button>
        ))}
      </section>
      <main>
        <div className="side">
          <LeadForm onDone={refresh} />
          <CsvUpload onProgress={refresh} />
          <SettingsPanel />
        </div>
        <LeadTable leads={data.leads} counts={data.counts} filter={filter} loading={loading}
          onFilter={setFilter} onOpen={setOpenId} />
      </main>
      {openId && <LeadDrawer id={openId} onClose={() => setOpenId(null)} onChanged={refresh} />}
    </>
  )
}
