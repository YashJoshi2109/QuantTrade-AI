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
  est_cost_usd: number | null
  est_cost_per_answer_usd: number | null
}

export type PlanRoutingData = {
  window_hours: number
  available: boolean
  groups: PlanRoutingGroup[]
  feature: { on: boolean; model: string | null; rollout_pct: number; fallback: string }
  brake: { open: boolean; seconds_left?: number; reason?: string | null; cooloff_s?: number }
}

export const BUCKET_LABEL: Record<string, string> = {
  paid: 'Paid (best model)',
  free_model: 'Free: cheaper model',
  free_control: 'Free: normal model (control)',
}

/** Brake wording shared by the table and its tests. */
export function brakeText(b: PlanRoutingData['brake']): string {
  if (!b?.open) return 'armed'
  const min = Math.max(1, Math.round((b.seconds_left || 0) / 60))
  return `OPEN, ${min} min left${b.reason ? `: ${b.reason}` : ''}`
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
            label={!f?.on ? 'Off' : data.brake.open ? 'Brake open' : `On · ${f.rollout_pct}%`}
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
                      <tr>{['Bucket', 'Model', 'Answers', 'Post-check pass', 'Median latency', 'Fallbacks', 'Est. cost', 'Per answer'].map((h) => <th key={h} className={th}>{h}</th>)}</tr>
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
                        <dt className="text-slate-500">Est. cost</dt><dd className="text-right tabular-nums">{g.est_cost_usd == null ? '—' : fmtUsd(g.est_cost_usd, 4)}</dd>
                      </dl>
                    </li>
                  ))}
                </ul>
              </>
            )}
            <Note>The brake stops new free requests going to the cheaper model when its post-check failure rate runs more than 5 points above the control, or more than 10% of its requests fail or fail over, for 30 minutes (at least 30 answers in the last hour).</Note>
          </>
        )}
      </Card>
    </div>
  )
}
