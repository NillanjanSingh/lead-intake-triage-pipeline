export type Status = 'PENDING' | 'AUTO_QUALIFIED' | 'NEEDS_REVIEW' | 'APPROVED' | 'REJECTED'
export type Filter = 'ALL' | Status
export type Source = 'email' | 'form' | 'dm' | 'transcript'

export interface Extracted {
  contact_name: string | null
  email: string | null
  company_name: string | null
  company_domain: string | null
  intent: string | null
  urgency: string | null
  budget: string | null
  summary: string | null
  confidence_score: number | null
  missing_fields: string[]
}

export interface Enrichment {
  domain_valid: boolean | null
  is_free_email: boolean | null
  website_live: boolean | null
  website_status_code: number | null
  website_title: string | null
  enrichment_errors: string[]
}

export interface LeadSummary {
  lead_id: string
  created_at: string
  source: string
  status: Status
  contact_name: string | null
  email: string | null
  company_name: string | null
  intent: string | null
  urgency: string | null
  confidence_score: number | null
  routing_reason: string | null
  preview: string
}

export interface LeadList {
  leads: LeadSummary[]
  counts: Record<Filter, number>
  filter: Filter
}

export interface TraceEvent {
  step: string
  detail: Record<string, unknown> | null
  created_at: string
}

export interface Delivery {
  attempt: number
  status_code: number | null
  error: string | null
  destination: string
  ok: boolean
  created_at: string
}

export interface LeadDetail {
  lead_id: string
  status: Status
  duplicate: boolean
  extracted: Extracted | null
  enrichment: Enrichment | null
  routing_reason: string | null
  source: string
  external_id: string | null
  raw_text: string
  created_at: string
  updated_at: string
  events: TraceEvent[]
  webhook_deliveries: Delivery[]
}

export interface IngestResult {
  lead_id: string
  status: Status
  duplicate: boolean
  extracted: Extracted | null
  enrichment: Enrichment | null
  routing_reason: string | null
}

export interface SettingsView {
  webhook_configured: boolean
  webhook_url_masked: string | null
}

export interface BatchRow {
  row: number
  status: string
  preview: string | null
  lead_id: string | null
  lead_status: Status | null
  duplicate: boolean
  error: string | null
}

export interface Batch {
  batch_id: string
  filename: string | null
  status: 'running' | 'done'
  total: number
  finished: number
  succeeded: number
  failed: number
  duplicates: number
  by_lead_status: Record<string, number>
  rows?: BatchRow[]
}
