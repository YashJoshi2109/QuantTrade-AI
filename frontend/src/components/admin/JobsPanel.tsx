'use client'

/**
 * Admin: run allowlisted scheduled jobs now (POST /admin/jobs/run) and read the
 * latest end-of-day verification (GET /admin/data/verification).
 * Runs take the scheduler's own lock server-side, so they never overlap a
 * scheduled run; every start is written to the audit log with its reason.
 */
import { useState } from 'react'
import { Play } from 'lucide-react'
import { Card, CardSkeleton, ErrorBox, Note, TableWrap, td, th, useAdminQuery } from '@/components/admin/AdminUI'
import { adminPost, fmtAgo, fmtInt, skipSummary } from '@/lib/admin'
import { cn } from '@/lib/utils'

const STATE_TONE: Record<string, string> = {
  running: 'text-blue-700 dark:text-blue-300',
  done: 'text-emerald-700 dark:text-emerald-400',
  failed: 'text-red-600 dark:text-red-400',
}
const SEV_TONE: Record<string, string> = {
  critical: 'bg-red-500/10 text-red-700 dark:text-red-300',
  warning: 'bg-amber-500/10 text-amber-800 dark:text-amber-300',
  info: 'bg-slate-500/10 text-slate-700 dark:text-slate-300',
}

export function JobsCard() {
  const jobs = useAdminQuery<any>('/jobs', { refetchMs: 4000 })
  const [session, setSession] = useState('')
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [msg, setMsg] = useState<{ tone: 'ok' | 'err'; text: string } | null>(null)

  async function run(job: string, needsSession: boolean) {
    setMsg(null)
    if (reason.trim().length < 5) {
      setMsg({ tone: 'err', text: 'Add a reason (at least 5 characters); it goes to the audit log.' })
      return
    }
    setBusy(job)
    try {
      const s = await adminPost<any>('/jobs/run', { job, reason: reason.trim(), session_date: needsSession && session ? session : undefined })
      setMsg({ tone: 'ok', text: `Started ${s.label}${s.session_date ? ` for ${s.session_date}` : ''}.` })
      jobs.refetch?.()
    } catch (e) {
      setMsg({ tone: 'err', text: e instanceof Error ? e.message : 'Could not start the job' })
    } finally {
      setBusy(null)
    }
  }

  return (
    <Card title="Run jobs now" subtitle={jobs.data ? `Default session: ${jobs.data.default_session} (last NYSE trading day)` : 'Loading…'}>
      {jobs.error && <ErrorBox error={jobs.error} />}
      {!jobs.data ? <CardSkeleton rows={4} className="border-0 p-0" /> : (
        <>
          <div className="mb-3 grid gap-2 sm:grid-cols-[180px_1fr]">
            <label className="text-xs text-slate-500">
              Session date
              <input type="date" value={session} onChange={(e) => setSession(e.target.value)} placeholder={jobs.data.default_session}
                className="mt-1 w-full rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs dark:border-slate-700 dark:bg-[#0a1120]" />
            </label>
            <label className="text-xs text-slate-500">
              Reason (audit log)
              <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="e.g. backfill Friday 2026-11-27 after deploy"
                className="mt-1 w-full rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs dark:border-slate-700 dark:bg-[#0a1120]" />
            </label>
          </div>
          {msg && <p role="status" className={cn('mb-3 text-xs', msg.tone === 'ok' ? 'text-emerald-700 dark:text-emerald-400' : 'text-red-600 dark:text-red-400')}>{msg.text}</p>}
          <ul className="divide-y divide-slate-100 dark:divide-slate-800/70">
            {jobs.data.jobs.map((j: any) => (
              <li key={j.id} className="flex flex-wrap items-center justify-between gap-2 py-2.5">
                <div className="min-w-0">
                  <p className="text-sm font-medium">{j.label}</p>
                  <p className="text-[11px] text-slate-500">
                    <span className="font-mono">{j.id}</span>{j.needs_session ? ' · uses the session date' : ''}
                    {j.last && (
                      <> · last: <span className={STATE_TONE[j.last.state] || ''}>{j.last.state}</span>
                        {j.last.session_date ? ` for ${j.last.session_date}` : ''} {fmtAgo(j.last.finished_at || j.last.started_at)}
                        {j.last.error ? ` · ${j.last.error}` : ''}</>
                    )}
                  </p>
                  {j.last?.result && <pre className="mt-1 max-h-24 overflow-auto rounded bg-slate-50 p-1.5 text-[10px] dark:bg-slate-900">{JSON.stringify(j.last.result, null, 1)}</pre>}
                </div>
                <button type="button" onClick={() => run(j.id, j.needs_session)} disabled={busy !== null || j.last?.state === 'running'}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-semibold text-white disabled:opacity-50">
                  <Play className="h-3 w-3" aria-hidden /> {j.last?.state === 'running' ? 'Running…' : busy === j.id ? 'Starting…' : 'Run now'}
                </button>
              </li>
            ))}
          </ul>
          <Note>Runs use the scheduler&apos;s lock, so they never overlap a scheduled run. Session jobs accept NYSE trading days from the last 14 days.</Note>
        </>
      )}
    </Card>
  )
}

export function VerificationCard() {
  const [severity, setSeverity] = useState<'' | 'critical' | 'warning' | 'info'>('')
  const v = useAdminQuery<any>(`/data/verification?page_size=50${severity ? `&severity=${severity}` : ''}`, { refetchMs: 10000 })
  const run = v.data?.run
  return (
    <Card title="Latest end-of-day verification"
      subtitle={run ? `Session ${run.session_date} · ${run.status} · finished ${fmtAgo(run.finished_at)}` : v.data ? 'No run recorded yet' : 'Loading…'}
      right={
        <select value={severity} onChange={(e) => setSeverity(e.target.value as typeof severity)} aria-label="Severity"
          className="rounded-lg border border-slate-200 bg-white px-2 py-1 text-xs dark:border-slate-700 dark:bg-[#0a1120]">
          <option value="">All severities</option><option value="critical">Critical</option><option value="warning">Warning</option><option value="info">Info</option>
        </select>
      }>
      {v.error && <ErrorBox error={v.error} />}
      {!v.data ? <CardSkeleton rows={5} className="border-0 p-0" /> : !run ? (
        <p className="text-sm text-slate-500">Nothing yet. Run the verification above, or wait for the 22:15 UTC run after the next close.</p>
      ) : (
        <>
          {run.counts && (
            <p className="mb-3 flex flex-wrap gap-3 text-xs text-slate-600 dark:text-slate-300">
              {Object.entries(run.counts).map(([k, val]) => <span key={k}><span className="text-slate-400">{k}</span> {typeof val === 'number' ? fmtInt(val) : JSON.stringify(val)}</span>)}
            </p>
          )}
          <TableWrap>
            <thead><tr>{['Severity', 'Kind', 'Ticker', 'Portfolio', 'Expected', 'Actual', 'Detail'].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
            <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
              {v.data.issues.length === 0 && <tr><td className={td} colSpan={7}>No issues{severity ? ` at ${severity}` : ''}.</td></tr>}
              {v.data.issues.map((i: any, n: number) => (
                <tr key={n}>
                  <td className={td}><span className={cn('rounded px-1.5 py-0.5 text-[11px] font-semibold', SEV_TONE[i.severity])}>{i.severity}</span></td>
                  <td className={`${td} font-mono text-[11px]`}>{i.kind}</td>
                  <td className={td}>{i.ticker ?? '—'}</td>
                  <td className={td}>{i.portfolio_id ?? '—'}</td>
                  <td className={`${td} tabular-nums`}>{i.expected ?? '—'}</td>
                  <td className={`${td} tabular-nums`}>{i.actual ?? '—'}</td>
                  <td className={`${td} max-w-[360px] truncate text-[11px]`} title={i.detail}>{i.detail}</td>
                </tr>
              ))}
            </tbody>
          </TableWrap>
          <p className="mt-2 text-xs text-slate-500">{fmtInt(v.data.total)} issue{v.data.total === 1 ? '' : 's'} in this run{severity ? ` (${severity})` : ''}.</p>
        </>
      )}
    </Card>
  )
}

const BUCKET_TONE: Record<string, string> = {
  '<=45d': 'text-emerald-700 dark:text-emerald-400',
  '46-100d': 'text-slate-700 dark:text-slate-200',
  '101-135d': 'text-amber-700 dark:text-amber-400',
  '>135d': 'text-red-600 dark:text-red-400',
  none: 'text-red-600 dark:text-red-400',
}

/** How old the newest stored SEC filing is across the stock-page universe, the worst
 *  tickers with the refresh job's reason (GET /admin/data/statements), and the last
 *  AI brief run's skip reasons. Read from the database only. */
export function StatementFreshnessCard() {
  const q = useAdminQuery<any>('/data/statements', { refetchMs: 30000 })
  const d = q.data
  const b = d?.briefs
  return (
    <Card title="Financial statement freshness"
      subtitle={d ? `${fmtInt(d.universe)} tickers · age of the newest stored 10-K/10-Q filing · refresh job runs hourly, or use Run jobs now` : 'Loading…'}>
      {q.error && <ErrorBox error={q.error} />}
      {!d ? <CardSkeleton rows={4} className="border-0 p-0" /> : (
        <>
          <dl className="mb-3 grid grid-cols-2 gap-2 sm:grid-cols-5">
            {Object.entries(d.buckets || {}).map(([k, n]) => (
              <div key={k} className="rounded-lg border border-slate-200 px-3 py-2 dark:border-slate-700">
                <dt className="text-[11px] uppercase text-slate-500">{k === 'none' ? 'No filings' : k}</dt>
                <dd className={cn('text-lg font-semibold tabular-nums', BUCKET_TONE[k])}>{fmtInt(n as number)}</dd>
              </div>
            ))}
          </dl>
          {Object.keys(d.refresh_states || {}).length > 0 && (
            <p className="mb-3 text-xs text-slate-600 dark:text-slate-300">
              Refresh job: {Object.entries(d.refresh_states).map(([k, n]) => `${k.replace(/_/g, ' ')} ${n}`).join(' · ')} · never checked {fmtInt(d.never_checked)}
            </p>
          )}
          <TableWrap>
            <thead><tr>{['Ticker', 'Newest filing', 'Age', 'Refresh', 'Reason'].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
            <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
              {d.worst.length === 0 && <tr><td className={td} colSpan={5}>Nothing older than 100 days.</td></tr>}
              {d.worst.map((w: any) => (
                <tr key={w.symbol}>
                  <td className={`${td} font-mono`}>{w.symbol}</td>
                  <td className={td}>{w.newest_filed ?? '—'}</td>
                  <td className={cn(td, 'tabular-nums', BUCKET_TONE[w.bucket])}>{w.age_days == null ? 'none' : `${w.age_days} d`}</td>
                  <td className={td}>{w.refresh_status ? w.refresh_status.replace(/_/g, ' ') : 'not checked'}</td>
                  <td className={`${td} max-w-[420px] whitespace-normal text-[11px] text-slate-500`}>{w.reason || ''}</td>
                </tr>
              ))}
            </tbody>
          </TableWrap>
          <p className="mt-2 text-xs text-slate-500">
            Showing {fmtInt(d.worst.length)} of {fmtInt(d.worst_total)} tickers older than 100 days or without filings. Foreign filers (20-F / 40-F) are listed with their reason and are not retried for 90 days.
          </p>
          {b && (
            <p className="mt-3 text-xs text-slate-600 dark:text-slate-300">
              Last AI brief run #{b.id} <b>{b.status}</b> {fmtAgo(b.finished_at || b.started_at)}: {fmtInt(b.considered)} considered, {fmtInt(b.submitted)} submitted
              {skipSummary(b.skip_reasons) ? ` · skipped: ${skipSummary(b.skip_reasons)}` : ''}{b.note ? ` · ${b.note}` : ''}
            </p>
          )}
          <Note>Read from the database only (no SEC calls). Companies SEC lists a newer filing for are synced by the refresh job; &quot;sec lag&quot; means SEC&apos;s API has not published that filing&apos;s facts yet.</Note>
        </>
      )}
    </Card>
  )
}

const QUOTE_BUCKETS: [string, string, string][] = [
  ['latest_session', 'Latest session', 'text-emerald-700 dark:text-emerald-400'],
  ['previous_session', 'Previous session', 'text-slate-700 dark:text-slate-200'],
  ['3_to_10_days', '3-10 days', 'text-amber-700 dark:text-amber-400'],
  ['10_plus_days', '10+ days', 'text-red-600 dark:text-red-400'],
  ['none', 'No price', 'text-red-600 dark:text-red-400'],
]

/** How old the stored price PRINTS are across the stock-page universe (GET /admin/data/quotes):
 *  counts by print-time bucket and source, the worst symbols, and the symbols excluded as dead.
 *  Judged by when the price printed, never by when its row was written. Database only. */
export function QuoteFreshnessCard() {
  const q = useAdminQuery<any>('/data/quotes', { refetchMs: 30000 })
  const d = q.data
  const sources = d ? Object.entries(d.by_source || {}) as [string, Record<string, number>][] : []
  return (
    <Card title="Stock quote freshness"
      subtitle={d ? `${fmtInt(d.universe)} tickers · session each stored regular price belongs to · latest session ${d.latest_session ?? '—'}` : 'Loading…'}>
      {q.error && <ErrorBox error={q.error} />}
      {!d ? <CardSkeleton rows={4} className="border-0 p-0" /> : (
        <>
          <dl className="mb-3 grid grid-cols-2 gap-2 sm:grid-cols-5">
            {QUOTE_BUCKETS.map(([k, label, tone]) => (
              <div key={k} className="rounded-lg border border-slate-200 px-3 py-2 dark:border-slate-700">
                <dt className="text-[11px] uppercase text-slate-500">{label}</dt>
                <dd className={cn('text-lg font-semibold tabular-nums', tone)}>{fmtInt((d.buckets || {})[k] ?? 0)}</dd>
              </div>
            ))}
          </dl>
          {d.attribution && (
            <p className="mb-3 text-xs text-slate-600 dark:text-slate-300">
              Session attributed by: verified against a held close {fmtInt(d.attribution.verified_reference)} · regular-session trade {fmtInt(d.attribution.provider_print)} ·
              fetch time and calendar only {fmtInt(d.attribution.fetch_time)} · stored before this rule {fmtInt(d.attribution.unknown)} ·
              contradicted by what we hold (refetched) {fmtInt(d.contradicted ?? 0)}
            </p>
          )}
          {sources.length > 0 && (
            <TableWrap>
              <thead><tr>{['Source', ...QUOTE_BUCKETS.map(([, l]) => l)].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
                {sources.map(([src, counts]) => (
                  <tr key={src}>
                    <td className={`${td} font-mono`}>{src}</td>
                    {QUOTE_BUCKETS.map(([k]) => <td key={k} className={`${td} tabular-nums`}>{fmtInt(counts[k] ?? 0)}</td>)}
                  </tr>
                ))}
              </tbody>
            </TableWrap>
          )}
          <div className="mt-3" />
          <TableWrap>
            <thead><tr>{['Ticker', 'Source', 'Regular close of', 'Age', 'Overnight/extended print', 'Attributed by', 'Attempts', 'Row written'].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
            <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
              {d.worst.length === 0 && <tr><td className={td} colSpan={8}>Every ticker has a latest-session price.</td></tr>}
              {d.worst.map((w: any) => (
                <tr key={w.symbol}>
                  <td className={`${td} font-mono`}>{w.symbol}</td>
                  <td className={td}>{w.source}</td>
                  <td className={td}>{w.print_time ? w.print_time.slice(0, 16).replace('T', ' ') : 'none'}</td>
                  <td className={cn(td, 'tabular-nums', w.bucket === '10_plus_days' || w.bucket === 'none' ? 'text-red-600 dark:text-red-400' : 'text-amber-700 dark:text-amber-400')}>
                    {w.age_days == null ? 'none' : `${w.age_days} d`}
                  </td>
                  <td className={td}>{w.extended_print_time ? `${w.extended_print_time.slice(0, 16).replace('T', ' ')} (${w.extended_age_days} d old)` : '—'}</td>
                  <td className={td}>{(w.session_source || 'before rule').replace(/_/g, ' ')}{w.contradicted ? ' · contradicted' : ''}</td>
                  <td className={`${td} tabular-nums`}>{fmtInt(w.attempts)}</td>
                  <td className={td}>{fmtAgo(w.row_fetched_at)}</td>
                </tr>
              ))}
            </tbody>
          </TableWrap>
          <p className="mt-2 text-xs text-slate-500">
            Showing {fmtInt(d.worst.length)} of {fmtInt(d.worst_total)} tickers without a latest-session price, oldest print first. &quot;Regular close of&quot; is the session the regular price belongs to; the overnight/extended print is dated separately and may be days old on a current close. &quot;Row written&quot; says nothing about how old the price is.
          </p>
          {d.dead_total > 0 && (
            <p className="mt-3 text-xs text-slate-600 dark:text-slate-300">
              Excluded from market coverage as dead ({fmtInt(d.dead_total)}; old print and repeated failed refetches, still retried daily): {d.dead.join(', ')}{d.dead_total > d.dead.length ? ' …' : ''}
            </p>
          )}
          <Note>Read from the database only (no provider calls). Overview, movers and the status page use the same print-time rule.</Note>
        </>
      )}
    </Card>
  )
}
