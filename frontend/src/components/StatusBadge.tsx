import type { Status } from '../types'

const LABELS: Record<Status, string> = {
  PENDING: 'Processing',
  AUTO_QUALIFIED: 'Auto-qualified',
  NEEDS_REVIEW: 'Needs review',
  APPROVED: 'Approved',
  REJECTED: 'Rejected',
}

const statusLabel = (s: string) => LABELS[s as Status] ?? s

export default function StatusBadge({ status }: { status: Status }) {
  return <span className={`badge badge-${status}`}>{statusLabel(status)}</span>
}
