import type { Filter, LeadSummary } from '../types'
import { api } from '../api'
import StatusBadge from './StatusBadge'

const TABS: { id: Filter; label: string }[] = [
  { id: 'ALL', label: 'All' },
  { id: 'AUTO_QUALIFIED', label: 'Auto-qualified' },
  { id: 'NEEDS_REVIEW', label: 'Needs review' },
  { id: 'APPROVED', label: 'Approved' },
  { id: 'REJECTED', label: 'Rejected' },
]

interface Props {
  leads: LeadSummary[]
  counts: Record<string, number>
  filter: Filter
  loading: boolean
  onFilter: (f: Filter) => void
  onOpen: (id: string) => void
}

export default function LeadTable({ leads, counts, filter, loading, onFilter, onOpen }: Props) {
  return (
    <section className="card wide">
      <div className="toolbar">
        <h2>Leads</h2>
        <a className="button" href={api.exportUrl(filter)} download>Export CSV</a>
      </div>
      <div className="tabs" role="tablist">
        {TABS.map((t) => (
          <button key={t.id} role="tab" aria-selected={filter === t.id} className={filter === t.id ? 'tab active' : 'tab'}
            onClick={() => onFilter(t.id)}>
            {t.label} <span className="count">{counts[t.id] ?? 0}</span>
          </button>
        ))}
      </div>
      {leads.length === 0 ? (
        <p className="empty">{loading ? 'Loading…' : 'No leads here yet. Submit one or upload a CSV.'}</p>
      ) : (
        <div className="scroll">
          <table>
            <thead>
              <tr><th>Received</th><th>Contact</th><th>Company</th><th>Intent</th><th>Conf.</th><th>Status</th><th>Why</th></tr>
            </thead>
            <tbody>
              {leads.map((l) => (
                <tr key={l.lead_id} tabIndex={0} onClick={() => onOpen(l.lead_id)}
                  onKeyDown={(e) => e.key === 'Enter' && onOpen(l.lead_id)}>
                  <td>{new Date(l.created_at).toLocaleString()}</td>
                  <td>{l.contact_name ?? <span className="muted">—</span>}<div className="muted small">{l.email ?? l.preview.slice(0, 40)}</div></td>
                  <td>{l.company_name ?? <span className="muted">—</span>}</td>
                  <td>{l.intent ?? '—'}</td>
                  <td>{l.confidence_score != null ? l.confidence_score.toFixed(2) : '—'}</td>
                  <td><StatusBadge status={l.status} /></td>
                  <td className="reason">{l.routing_reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
