/**
 * Model governance data for the MLOps page: the governed live version, the
 * edge key state, the newest monitoring report and change proposals.
 * Admin-only API (`/api/v1/mlops/governance/*`); shared by the desktop and
 * mobile MLOps views.
 */
import { mlopsFetch, type FetchOutcome } from '@/lib/mlopsStatus'

const API = process.env.NEXT_PUBLIC_API_URL || ''

export const GOVERNED_MODELS = ['lstm_h7', 'lstm_h1'] as const

export interface ServingState {
  model_name: string
  status: string
  reason: string
  governed: boolean
  version_id: string | null
  artifact_sha256: string | null
  pointer_revision: number | null
}

export interface EdgeState {
  state: 'in_sync' | 'pending' | 'never_synced' | 'no_pointer'
  key: string
  pointer_version: string | null
  last_sync: { status?: string; version?: string | null; error?: string | null; occurred_at?: string } | null
}

export type CheckStatus = 'ok' | 'warn' | 'breach' | 'not_evaluated'

export interface MonitoringReport {
  report_id: string
  model_name: string
  version_id: string | null
  created_at: string
  status: 'ok' | 'warn' | 'breach' | 'no_live_model'
  reasons: string[]
  dataset_ref: { status: string; id?: string; sha256?: string }
  metrics: { checks?: Record<string, { status: CheckStatus; reason?: string }> }
  thresholds?: { monitoring_config_status?: string }
}

export interface Proposal {
  proposal_id: string
  kind: string
  model_name: string
  target_version_id: string | null
  summary: string
  reason: string
  status: 'opened' | 'evidence_attached' | 'approved' | 'rejected' | 'executed' | 'withdrawn'
  opened_by: string
  opened_by_kind: 'human' | 'automated'
  created_at: string
  missing_evidence: string[]
  monitoring_report_id: string | null
  approval: { approved_by: string; approved_at: string; reason: string } | null
}

export interface GovernanceSummary {
  model_name: string
  serving: ServingState
  edge: EdgeState
  monitoring: MonitoringReport | null
  proposals: Proposal[]
}

export interface Lineage {
  version_id: string
  is_live: boolean
  code_commit: Recorded<string>
  dataset_manifest: { status: string; id?: string; sha256?: string }
  feature_list: Recorded<string[]>
  gate_report: { verdict?: string; gates_passed?: number; gates_total?: number }
  gate_config: { sha256: string; approval: Recorded<{ approved_by?: string; reference?: string }> }
  promotions: { event_type: string; actor: string; occurred_at: string; proposal_id?: string | null }[]
  approvals: { approved_by: string; approved_at: string; proposal_id: string }[]
  monitoring_reports: { report_id: string; status: string; created_at: string }[]
}
type Recorded<T> = { status: 'recorded'; value: T } | { status: 'not_recorded' }

export function fetchGovernance(model: string): Promise<FetchOutcome<GovernanceSummary>> {
  return mlopsFetch<GovernanceSummary>(`/api/v1/mlops/governance/summary?model=${encodeURIComponent(model)}`)
}

export function fetchLineage(model: string): Promise<FetchOutcome<Lineage>> {
  return mlopsFetch<Lineage>(`/api/v1/mlops/governance/lineage?model=${encodeURIComponent(model)}`)
}

/** Approve or reject. The server takes the approver from the signed-in admin, never from this body. */
export async function decideProposal(
  proposalId: string, decision: 'approve' | 'reject', reason: string,
): Promise<{ ok: true } | { ok: false; message: string }> {
  try {
    const res = await fetch(`${API}/api/v1/mlops/governance/proposals/${encodeURIComponent(proposalId)}/${decision}`, {
      method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason }),
    })
    if (res.ok) return { ok: true }
    const body = await res.json().catch(() => ({}))
    return { ok: false, message: typeof body?.detail === 'string' ? body.detail : `HTTP ${res.status}` }
  } catch {
    return { ok: false, message: 'Could not reach the backend.' }
  }
}

export type Tone = 'ok' | 'warn' | 'bad' | 'muted'

export function statusTone(status?: string | null): Tone {
  switch (status) {
    case 'ok': case 'governed': case 'in_sync': case 'executed': case 'approved': return 'ok'
    case 'warn': case 'not_evaluated': case 'pending': case 'never_synced': case 'opened':
    case 'evidence_attached': return 'warn'
    case 'breach': case 'rejected': return 'bad'
    default: return 'muted'
  }
}

/** Which decisions the page offers for a proposal. Execution is a CLI / API act, not a button here. */
export function allowedDecisions(p: Pick<Proposal, 'status' | 'missing_evidence'>): ('approve' | 'reject')[] {
  if (p.status === 'opened') return ['reject']
  if (p.status === 'evidence_attached') return p.missing_evidence.length ? ['reject'] : ['approve', 'reject']
  return []
}

/** Times are shown in US Central. */
export function centralTime(iso?: string | null): string {
  if (!iso) return '--'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return '--'
  return d.toLocaleString('en-US', {
    timeZone: 'America/Chicago', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
    timeZoneName: 'short',
  })
}

export function servingHeadline(s: ServingState): string {
  return s.governed && s.version_id ? `Serving ${s.version_id}` : 'No governed model is being served'
}
