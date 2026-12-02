'use client'

import { Card, CardSkeleton, ErrorBox, Note, StatusPill, TableWrap, td, th, useAdminQuery, Val } from '@/components/admin/AdminUI'
import { fmtInt, fmtMs, fmtPct, fmtUsd } from '@/lib/admin'

export type PlanRoutingGroup = {
  bucket: 'paid' | 'free_model' | 'free_control' | string
  model: string
  answers: number
  postcheck_pass_rate: number | null
  median_latency_ms: number | null
  fallbacks: number
  errors: number
  truncated: number
  est_cost_usd: number | null
  est_cost_per_answer_usd: number | null
}

export type PlanRoutingData = {
  window_hours: number
  available: boolean
  groups: PlanRoutingGroup[]
  feature: { on: boolean; model: string | null; rollout_pct: number; fallback: string }
  brake: {
    open: boolean; seconds_left?: number; reason?: string | null; permanent?: boolean; stage?: number
    stage_known?: boolean; relative_skipped?: string | null; available?: boolean; cooling_off?: boolean; confirming?: boolean; baseline_stale?: boolean
  }
}

export const BUCKET_LABEL: Record<string, string> = {
  paid: 'Paid (best model)',
  free_model: 'Free: cheaper model',
  free_control: 'Free: normal model (control)',
}

/** Brake wording shared by the table and its tests. */
export function brakeText(b: PlanRoutingData['brake']): string {
  if (b?.available === false) return 'state unavailable (Redis not readable): free users stay on the normal chain'
  const extra = [
    b?.baseline_stale ? 'baseline stale: the absolute floor applies' : null,
    b?.confirming ? 'confirming a possible problem on fresh answers' : null,
    b?.relative_skipped || null,
  ].filter(Boolean).join('; ')
  if (!b?.open) return `armed${extra ? ` (${extra})` : ''}`
  if (b.permanent) return `OFF until an operator resets it${b.reason ? `: ${b.reason}` : ''}${extra ? ` (${extra})` : ''}`
  const min = Math.max(1, Math.round((b.seconds_left || 0) / 60))
  return `OPEN, ${min} min left, stage ${b.stage ?? 1}${b.reason ? `: ${b.reason}` : ''}${extra ? ` (${extra})` : ''}`
}

/** GET /admin/ai/plan-routing: answers, post-check pass rate, median latency, fallbacks and cost per plan bucket and model (24 h). */
export function PlanRoutingCard() {
  const { data, error, refetch } = useAdminQuery<PlanRoutingData>('/ai/plan-routing', { refetchMs: 60_000 })
  const f = data?.feature
  return (
    <div className="mt-4">
      <Card
        title="Free-user model rollout"
        subtitle={`Answers by plan bucket and model, last ${data?.window_hours ?? 24} hours (from the route log; no prompt or answer text)`}
        right={data ? (
          <StatusPill
            status={!f?.on ? 'not_configured' : data.brake.open ? 'down' : 'ok'}
            label={!f?.on ? 'Off' : data.brake.available === false ? 'Brake state unavailable' : data.brake.open ? (data.brake.permanent ? 'Brake: off until reset' : 'Brake open') : `On · ${f.rollout_pct}%`}
          />
        ) : undefined}
      >
        {error && <ErrorBox error={error} onRetry={() => refetch()} />}
        {!data ? <CardSkeleton rows={3} /> : (
          <>
            <div className="mb-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-600 dark:text-slate-300">
              <span>Free model <b>{f?.model || 'not set'}</b></span>
              <span>Rollout <b>{f?.rollout_pct ?? 0}%</b></span>
              <span>If it fails <b>{f?.fallback === 'none' ? 'no fallback' : 'use the normal chain'}</b></span>
              <span>Brake <b>{brakeText(data.brake)}</b></span>
            </div>
            {data.groups.length === 0 ? (
              <p className="text-xs text-slate-500 dark:text-slate-400">
                {data.available ? 'No routed answers in the last 24 hours.' : 'The route log is not available yet.'}
              </p>
            ) : (
              <>
                {/* desktop: table */}
                <div className="hidden md:block">
                  <TableWrap>
                    <thead>
                      <tr>{['Bucket', 'Model', 'Answers', 'Post-check pass', 'Median latency', 'Fallbacks', 'Empty / cut', 'Est. cost', 'Per answer'].map((h) => <th key={h} className={th}>{h}</th>)}</tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
                      {data.groups.map((g) => (
                        <tr key={`${g.bucket}:${g.model}`}>
                          <td className={td}>{BUCKET_LABEL[g.bucket] || g.bucket}</td>
                          <td className={`${td} font-mono text-[11px]`}>{g.model}</td>
                          <td className={td}>{fmtInt(g.answers)}</td>
                          <td className={td}><Val v={g.postcheck_pass_rate == null ? null : fmtPct(g.postcheck_pass_rate)} reason="No post-check results" /></td>
                          <td className={td}><Val v={g.median_latency_ms == null ? null : fmtMs(g.median_latency_ms)} /></td>
                          <td className={td}>{fmtInt(g.fallbacks)}</td>
                          <td className={td}>{fmtInt(g.truncated)}</td>
                          <td className={td}><Val v={g.est_cost_usd == null ? null : fmtUsd(g.est_cost_usd, 4)} /></td>
                          <td className={td}><Val v={g.est_cost_per_answer_usd == null ? null : fmtUsd(g.est_cost_per_answer_usd, 4)} /></td>
                        </tr>
                      ))}
                    </tbody>
                  </TableWrap>
                </div>
                {/* mobile: one card per row */}
                <ul className="space-y-2 md:hidden" data-testid="plan-routing-mobile">
                  {data.groups.map((g) => (
                    <li key={`m:${g.bucket}:${g.model}`} className="rounded-xl border border-slate-200 p-3 text-xs dark:border-slate-800">
                      <div className="font-semibold text-slate-900 dark:text-slate-100">{BUCKET_LABEL[g.bucket] || g.bucket}</div>
                      <div className="font-mono text-[11px] text-slate-500 dark:text-slate-400">{g.model}</div>
                      <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1">
                        <dt className="text-slate-500">Answers</dt><dd className="text-right tabular-nums">{fmtInt(g.answers)}</dd>
                        <dt className="text-slate-500">Post-check pass</dt><dd className="text-right tabular-nums">{g.postcheck_pass_rate == null ? '—' : fmtPct(g.postcheck_pass_rate)}</dd>
                        <dt className="text-slate-500">Median latency</dt><dd className="text-right tabular-nums">{g.median_latency_ms == null ? '—' : fmtMs(g.median_latency_ms)}</dd>
                        <dt className="text-slate-500">Fallbacks</dt><dd className="text-right tabular-nums">{fmtInt(g.fallbacks)}</dd>
                        <dt className="text-slate-500">Empty / cut</dt><dd className="text-right tabular-nums">{fmtInt(g.truncated)}</dd>
                        <dt className="text-slate-500">Est. cost</dt><dd className="text-right tabular-nums">{g.est_cost_usd == null ? '—' : fmtUsd(g.est_cost_usd, 4)}</dd>
                        <dt className="text-slate-500">Per answer</dt><dd className="text-right tabular-nums">{g.est_cost_per_answer_usd == null ? '—' : fmtUsd(g.est_cost_per_answer_usd, 4)}</dd>
                      </dl>
                    </li>
                  ))}
                </ul>
              </>
            )}
            <Note>The brake stops new free requests going to the cheaper model when its failure rate (post-check, errors, failovers, empty or cut answers) is significantly above the control by at least 5 points, or above 10% hard errors, or under 85% passing when no control is available. Needs 30 answers and a second, fresh sample to confirm. Cool-off grows 30 min, 2 h, 6 h, then stays off until an operator resets it. If the brake state cannot be read, free users stay on the normal chain.</Note>
          </>
        )}
      </Card>
    </div>
  )
}
