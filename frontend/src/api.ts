import type { Batch, Filter, IngestResult, LeadDetail, LeadList, SettingsView, Source } from './types'

export const API_URL = (import.meta.env.VITE_API_URL ?? 'http://localhost:8000').replace(/\/+$/, '')

/** Error shape returned by the backend: {"error","message","field"?}. */
export class ApiError extends Error {
  status: number
  code: string
  field?: string
  constructor(status: number, code: string, message: string, field?: string) {
    super(message)
    this.status = status
    this.code = code
    this.field = field
  }
}

// --- "waking up" state: a free Render instance sleeps when idle and the first request can take ~30-60s.
// If any request is still pending after WAKE_AFTER_MS we tell the UI, and clear it when requests settle.
const WAKE_AFTER_MS = 4000
let pending = 0
let waking = false
const listeners = new Set<(w: boolean) => void>()
const setWaking = (w: boolean) => {
  if (waking !== w) {
    waking = w
    listeners.forEach((l) => l(w))
  }
}
export function onWaking(cb: (w: boolean) => void): () => void {
  listeners.add(cb)
  return () => listeners.delete(cb)
}

async function request<T>(path: string, init: RequestInit = {}, timeoutMs = 90000): Promise<T> {
  pending++
  const wakeTimer = setTimeout(() => pending > 0 && setWaking(true), WAKE_AFTER_MS)
  const controller = new AbortController()
  const abortTimer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    let res: Response
    try {
      res = await fetch(API_URL + path, { ...init, signal: controller.signal })
    } catch {
      throw new ApiError(0, 'network', `Could not reach the API at ${API_URL}. It may be starting up; try again in a moment.`)
    }
    const text = await res.text()
    let body: unknown = null
    try {
      body = text ? JSON.parse(text) : null
    } catch {
      /* non-JSON body */
    }
    if (!res.ok) {
      const b = (body ?? {}) as { error?: string; message?: string; field?: string }
      throw new ApiError(res.status, b.error ?? 'http_error', b.message ?? `Request failed (${res.status})`, b.field)
    }
    return body as T
  } finally {
    clearTimeout(wakeTimer)
    clearTimeout(abortTimer)
    pending--
    if (pending === 0) setWaking(false)
  }
}

const json = (method: string, data: unknown): RequestInit => ({
  method,
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(data),
})

export const api = {
  health: () => request<{ status: string }>('/health'),
  listLeads: (filter: Filter) => request<LeadList>(`/api/leads?status=${filter}&limit=200`),
  getLead: (id: string) => request<LeadDetail>(`/api/leads/${id}`),
  ingest: (source: Source, raw_text: string) =>
    request<IngestResult>('/api/ingest', json('POST', { source, raw_text })),
  approve: (id: string, edits: Record<string, unknown>) =>
    request<{ lead: LeadDetail }>(`/api/leads/${id}/approve`, json('POST', { edits })),
  reject: (id: string, reason: string) =>
    request<{ lead: LeadDetail }>(`/api/leads/${id}/reject`, json('POST', { reason })),
  retryWebhook: (id: string) => request<Record<string, unknown>>(`/api/leads/${id}/webhook/retry`, { method: 'POST' }),
  getSettings: () => request<SettingsView>('/api/settings'),
  saveSettings: (webhook_url: string | null) => request<SettingsView>('/api/settings', json('PUT', { webhook_url })),
  uploadCsv: (file: File) => {
    const form = new FormData()
    form.append('file', file)
    return request<Batch>('/api/batches', { method: 'POST', body: form })
  },
  getBatch: (id: string) => request<Batch>(`/api/batches/${id}`),
  exportUrl: (filter: Filter) => `${API_URL}/api/leads/export.csv?status=${filter}`,
}
