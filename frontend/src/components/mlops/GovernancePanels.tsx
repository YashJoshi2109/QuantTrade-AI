'use client'

/**
 * Model governance panels — the same content on desktop (MLOps Overview tab)
 * and mobile (MobileMLOps Overview). `compact` only changes density.
 *
 * Read-only: the governed live version (or why nothing is served), the edge
 * key state, the newest monitoring report and the live version's lineage.
 * The only actions are Approve / Reject on a change proposal; the server
 * records the signed-in admin as the approver. Nothing here promotes, rolls
 * back or executes a proposal.
 */

import { useCallback, useEffect, useState } from 'react'
import { Activity, GitBranch, Info, RefreshCw, ShieldCheck, Vote } from 'lucide-react'
import { Skeleton } from '@/components/ui/skeleton'
import {
  allowedDecisions, centralTime, decideProposal, fetchGovernance, fetchLineage, GOVERNED_MODELS, servingHeadline,
  statusTone, type GovernanceSummary, type Lineage, type Proposal, type Tone,
} from '@/lib/mlGovernance'

const TONE: Record<Tone, string> = {
  ok: 'text-emerald-500 dark:text-emerald-400 bg-emerald-500/10 border-emerald-500/20',
  warn: 'text-amber-600 dark:text-amber-400 bg-amber-500/10 border-amber-500/20',
  bad: 'text-red-600 dark:text-red-400 bg-red-500/10 border-red-500/20',
  muted: 'text-fg-muted bg-surface-sunken border-line-subtle',
}

function Chip({ status, label }: { status?: string | null; label?: string }) {
  return (
    <span className={`text-[10px] px-2 py-0.5 rounded-full border font-semibold uppercase whitespace-nowrap ${TONE[statusTone(status)]}`}>
      {(label ?? status ?? 'unknown').replace(/_/g, ' ')}
    </span>
  )
}

function Panel({ icon: Icon, title, children, compact, right }: {
  icon: typeof Info; title: string; children: React.ReactNode; compact?: boolean; right?: React.ReactNode
}) {
  return (
    <section className="bg-surface-raised border border-line-subtle rounded-xl overflow-hidden">
      <div className={`${compact ? 'px-3 py-2.5' : 'px-4 py-3'} border-b border-line-subtle flex items-center gap-2`}>
        <Icon className="w-4 h-4 text-cyan-500 dark:text-cyan-400 shrink-0" />
        <h3 className="text-xs font-semibold text-fg-primary uppercase tracking-wider flex-1">{title}</h3>
        {right}
      </div>
      <div className={compact ? 'p-3' : 'p-4'}>{children}</div>
    </section>
  )
}

function Note({ text }: { text: string }) {
  return (
    <div className="flex items-start gap-2 text-xs text-fg-muted leading-relaxed">
      <Info className="w-3.5 h-3.5 mt-0.5 shrink-0" />
      <p>{text}</p>
    </div>
  )
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-start justify-between gap-3 py-1.5 border-b border-line-subtle last:border-0 text-xs">
      <span className="text-fg-muted shrink-0">{label}</span>
      <span className="text-fg-primary text-right break-all min-w-0">{children}</span>
    </div>
  )
}

function ProposalCard({ p, onDecided }: { p: Proposal; onDecided: () => void }) {
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const decisions = allowedDecisions(p)

  const decide = async (decision: 'approve' | 'reject') => {
    setBusy(true)
    setError(null)
    const out = await decideProposal(p.proposal_id, decision, reason.trim())
    setBusy(false)
    if (out.ok) { setReason(''); onDecided() } else setError(out.message)
  }

  return (
    <li className="border border-line-subtle rounded-lg p-3 space-y-2" data-testid={`proposal-${p.proposal_id}`}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs font-semibold text-fg-primary">{p.kind.replace(/_/g, ' ')}</span>
        <Chip status={p.status} />
        <span className="text-[10px] text-fg-muted ml-auto">{centralTime(p.created_at)}</span>
      </div>
      <p className="text-xs text-fg-primary break-words">{p.summary}</p>
      <p className="text-[11px] text-fg-muted break-words">{p.reason}</p>
      <p className="text-[11px] text-fg-muted">
        Opened by <span className="font-mono">{p.opened_by}</span> ({p.opened_by_kind})
        {p.target_version_id ? <> · candidate <span className="font-mono">{p.target_version_id}</span></> : null}
      </p>
      {p.missing_evidence.length > 0 && (
        <p className="text-[11px] text-amber-600 dark:text-amber-400">
          Missing evidence: {p.missing_evidence.join(', ')}. It cannot be approved yet.
        </p>
      )}
      {p.approval && (
        <p className="text-[11px] text-fg-muted">
          Approved by <span className="font-mono">{p.approval.approved_by}</span> at {centralTime(p.approval.approved_at)}:
          {' '}{p.approval.reason}
        </p>
      )}
      {decisions.length > 0 && (
        <div className="flex flex-col sm:flex-row gap-2 pt-1">
          <label className="sr-only" htmlFor={`reason-${p.proposal_id}`}>Reason for the decision</label>
          <input
            id={`reason-${p.proposal_id}`}
            value={reason}
            onChange={e => setReason(e.target.value)}
            placeholder="Reason (required, recorded with your name)"
            className="flex-1 min-w-0 text-xs px-2.5 py-2 rounded-md bg-surface-sunken border border-line-subtle text-fg-primary placeholder:text-fg-muted"
          />
          <div className="flex gap-2">
            {decisions.includes('approve') && (
              <button
                type="button" disabled={busy || reason.trim().length < 3} onClick={() => decide('approve')}
                className="flex-1 sm:flex-none min-h-[36px] px-3 text-xs font-semibold rounded-md border border-emerald-500/30 text-emerald-600 dark:text-emerald-400 bg-emerald-500/10 disabled:opacity-40"
              >Approve</button>
            )}
            <button
              type="button" disabled={busy || reason.trim().length < 3} onClick={() => decide('reject')}
              className="flex-1 sm:flex-none min-h-[36px] px-3 text-xs font-semibold rounded-md border border-red-500/30 text-red-600 dark:text-red-400 bg-red-500/10 disabled:opacity-40"
            >Reject</button>
          </div>
        </div>
      )}
      {p.status === 'approved' && (
        <p className="text-[11px] text-fg-muted">
          Approved, not executed. Executing is a separate recorded step:
          {' '}<code className="font-mono">python -m ml.governance proposal execute {p.proposal_id}</code>
        </p>
      )}
      {error && <p role="alert" className="text-[11px] text-red-600 dark:text-red-400 break-words">{error}</p>}
    </li>
  )
}

function LineageBlock({ model }: { model: string }) {
  const [state, setState] = useState<'idle' | 'loading' | 'error' | Lineage>('idle')
  const load = async () => {
    setState('loading')
    const out = await fetchLineage(model)
    setState(out.ok ? out.data : 'error')
  }
  if (state === 'idle') {
    return (
      <button type="button" onClick={load}
        className="text-xs font-semibold text-cyan-600 dark:text-cyan-400 min-h-[36px]">
        Show lineage of the live version
      </button>
    )
  }
  if (state === 'loading') return <Skeleton className="h-16 w-full" />
  if (state === 'error') return <Note text="Lineage could not be loaded." />
  const rec = <T,>(r: { status: string; value?: T }, show: (v: T) => React.ReactNode) =>
    r.status === 'recorded' && r.value !== undefined ? show(r.value) : <span className="text-fg-muted">not recorded</span>
  return (
    <div>
      <Row label="Code commit">{rec(state.code_commit, v => <span className="font-mono">{String(v).slice(0, 12)}</span>)}</Row>
      <Row label="Dataset manifest">
        {state.dataset_manifest.status === 'recorded'
          ? <span className="font-mono">{state.dataset_manifest.id} · {state.dataset_manifest.sha256?.slice(0, 12)}</span>
          : <span className="text-fg-muted">not recorded</span>}
      </Row>
      <Row label="Features">{rec(state.feature_list, v => `${v.length}`)}</Row>
      <Row label="Gate report">{state.gate_report.verdict} ({state.gate_report.gates_passed}/{state.gate_report.gates_total})</Row>
      <Row label="Gate config">
        <span className="font-mono">{state.gate_config.sha256.slice(0, 12)}</span>{' '}
        {rec(state.gate_config.approval, v => `approved by ${v.approved_by}`)}
      </Row>
      <Row label="Promotions">
        {state.promotions.length
          ? state.promotions.map(m => `${m.event_type} by ${m.actor} (${centralTime(m.occurred_at)})`).join('; ')
          : 'none'}
      </Row>
      <Row label="Approvals">
        {state.approvals.length ? state.approvals.map(a => `${a.approved_by} (${a.proposal_id})`).join('; ') : 'none recorded'}
      </Row>
      <Row label="Monitoring reports">{state.monitoring_reports.length}</Row>
    </div>
  )
}

export default function GovernancePanels({ compact = false }: { compact?: boolean }) {
  const [model, setModel] = useState<string>(GOVERNED_MODELS[0])
  const [data, setData] = useState<GovernanceSummary | null>(null)
  const [failure, setFailure] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)

  const load = useCallback(async () => {
    setLoading(true)
    const out = await fetchGovernance(model)
    if (out.ok && out.data && out.data.serving) {
      setData(out.data)
      setFailure(null)
    } else {
      setData(null)
      setFailure(out.ok ? 'The backend returned no governance data.'
        : out.reason === 'unauthorized' ? 'Model governance is visible to admins only.'
        : out.reason === 'network' ? 'Could not reach the backend.'
        : `The backend answered HTTP ${out.status ?? '?'} for model governance.`)
    }
    setLoading(false)
  }, [model])

  useEffect(() => { load() }, [load])

  const refresh = (
    <button type="button" onClick={load} aria-label="Refresh model governance"
      className="p-1.5 rounded-md text-fg-muted hover:text-fg-primary">
      <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
    </button>
  )
  const picker = (
    <select
      aria-label="Model" value={model} onChange={e => setModel(e.target.value)}
      className="text-xs bg-surface-sunken border border-line-subtle rounded-md px-2 py-1 text-fg-primary"
    >
      {GOVERNED_MODELS.map(m => <option key={m} value={m}>{m}</option>)}
    </select>
  )

  if (!data) {
    return (
      <Panel icon={ShieldCheck} title="Model governance" compact={compact} right={<>{picker}{refresh}</>}>
        {loading ? <Skeleton className="h-20 w-full" /> : <Note text={failure || 'Nothing to show yet.'} />}
      </Panel>
    )
  }

  const { serving, edge, monitoring, proposals } = data
  const checks = Object.entries(monitoring?.metrics?.checks ?? {})

  return (
    <div className={compact ? 'space-y-3' : 'space-y-4'} data-testid="governance-panels">
      <div className={compact ? 'space-y-3' : 'grid grid-cols-1 lg:grid-cols-2 gap-4'}>
        <Panel icon={ShieldCheck} title="Live model (governed)" compact={compact} right={<>{picker}{refresh}</>}>
          <div className="flex flex-wrap items-center gap-2 mb-2">
            <p className="text-sm font-semibold text-fg-primary break-all">{servingHeadline(serving)}</p>
            <Chip status={serving.governed ? 'governed' : 'breach'} label={serving.status} />
          </div>
          {!serving.governed && <Note text={`${serving.reason}. Predictions answer "not ready"; no other file is used.`} />}
          <div className="mt-2">
            <Row label="Model">{serving.model_name}</Row>
            <Row label="Artifact sha256">
              <span className="font-mono">{serving.artifact_sha256 ? serving.artifact_sha256.slice(0, 16) : '--'}</span>
            </Row>
            <Row label="Edge key"><Chip status={edge.state} /></Row>
            {edge.state === 'pending' && (
              <p className="text-[11px] text-amber-600 dark:text-amber-400 pt-1.5">
                The edge key does not match the pointer
                {edge.last_sync?.error ? ` (${edge.last_sync.error})` : ''}. The origin still serves the governed version.
                Repair: <code className="font-mono">python -m ml.governance edge-reconcile --repair</code>
              </p>
            )}
          </div>
          {serving.governed && <div className="mt-3"><LineageBlock key={`${model}-${serving.version_id}`} model={model} /></div>}
        </Panel>

        <Panel icon={Activity} title="Monitoring" compact={compact}
          right={monitoring ? <Chip status={monitoring.status} /> : undefined}>
          {!monitoring ? (
            <Note text="No monitoring report yet. The job is run by hand (python -m ml.monitoring run, or the manual ML Monitoring workflow); it is not scheduled." />
          ) : (
            <>
              <p className="text-[11px] text-fg-muted mb-2">
                {centralTime(monitoring.created_at)} · version <span className="font-mono">{monitoring.version_id ?? 'none'}</span>
                {' '}· data <span className="font-mono">
                  {monitoring.dataset_ref.status === 'recorded' ? monitoring.dataset_ref.id : 'not recorded'}
                </span>
                {monitoring.thresholds?.monitoring_config_status === 'provisional' ? ' · thresholds provisional' : ''}
              </p>
              {checks.length > 0 && (
                <ul className="flex flex-wrap gap-1.5 mb-2" aria-label="Monitoring checks">
                  {checks.map(([name, c]) => (
                    <li key={name}><Chip status={c.status} label={`${name}: ${c.status}`} /></li>
                  ))}
                </ul>
              )}
              <ul className="space-y-1">
                {monitoring.reasons.map((r, i) => (
                  <li key={i} className="text-[11px] text-fg-muted break-words">{r}</li>
                ))}
              </ul>
              {monitoring.status === 'breach' && (
                <p className="text-[11px] text-fg-muted mt-2">
                  A breach never changes the live model by itself. It opens a proposal below for a person to decide.
                </p>
              )}
            </>
          )}
        </Panel>
      </div>

      <Panel icon={Vote} title="Change proposals" compact={compact}
        right={<span className="text-[10px] text-fg-muted">{proposals.length}</span>}>
        {proposals.length === 0 ? (
          <Note text="No proposals. A monitoring breach, a workflow or a person can open one; only a person can approve it." />
        ) : (
          <ul className="space-y-2">
            {proposals.map(p => <ProposalCard key={p.proposal_id} p={p} onDecided={load} />)}
          </ul>
        )}
        <p className="text-[10px] text-fg-muted mt-3 flex items-center gap-1.5">
          <GitBranch className="w-3 h-3 shrink-0" />
          Approving records your sign-in identity, the time and your reason. It does not execute the change.
        </p>
      </Panel>
    </div>
  )
}
