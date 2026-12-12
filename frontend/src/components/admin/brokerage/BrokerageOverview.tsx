'use client'

import { AlertTriangle, CheckCircle2 } from 'lucide-react'
import { Card, CardSkeleton, ErrorBox, StatusPill, useAdminQuery } from '@/components/admin/AdminUI'
import { fmtAgo, fmtDate, fmtInt } from '@/lib/admin'
import {
  MODE_LABEL, STATUS_LABEL, defaultRuleText, missingRequirements, slotsRemainingText, type Overview,
} from '@/lib/adminBrokerage'

function Tile({ label, children, hint }: { label: string; children: React.ReactNode; hint?: string }) {
  return (
    <div className="rounded-xl bg-slate-50 px-3 py-2.5 dark:bg-slate-900/60">
      <dt className="text-[11px] text-slate-500 dark:text-slate-400">{label}</dt>
      <dd className="mt-0.5 text-sm font-semibold tabular-nums text-slate-900 dark:text-white">{children}</dd>
      {hint && <p className="mt-0.5 text-[10px] text-slate-400">{hint}</p>}
    </div>
  )
}

export default function BrokerageOverview() {
  const q = useAdminQuery<Overview>('/linked/overview')
  if (q.error) return <ErrorBox error={q.error} onRetry={() => q.refetch()} />
  const o = q.data
  if (!o) return <CardSkeleton rows={4} />
  const gaps = missingRequirements(o.missing)
  const plaid = o.slots.find((s) => s.provider === 'plaid')
  const snap = o.slots.find((s) => s.provider === 'snaptrade')
  const statuses = Object.entries(o.connections_by_status)
  return (
    <Card title="Overview" subtitle="Metadata only. Holdings, balances and account names are never shown on this page.">
      {o.ready ? (
        <p className="mb-3 flex items-center gap-2 text-xs font-medium text-emerald-700 dark:text-emerald-300">
          <CheckCircle2 className="h-4 w-4" aria-hidden /> Linked accounts are on and ready.
        </p>
      ) : (
        <div role="alert" className="mb-3 rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 text-xs text-amber-900 dark:border-amber-900 dark:bg-amber-950/50 dark:text-amber-200">
          <p className="flex items-center gap-2 font-semibold"><AlertTriangle className="h-4 w-4" aria-hidden /> Linked accounts are off for users.</p>
          <ul className="mt-1 list-disc pl-6">{gaps.map((g) => <li key={g}>{g}</li>)}</ul>
        </div>
      )}
      <dl className="grid grid-cols-2 gap-2 md:grid-cols-3 xl:grid-cols-4">
        <Tile label="Provider environment">
          <StatusPill tone={o.plaid_env === 'production' ? 'ok' : 'degraded'} label={o.plaid_env} />
        </Tile>
        <Tile label="Plaid slots left" hint={plaid ? `${fmtInt(plaid.used)} of ${fmtInt(plaid.limit)} used for good` : undefined}>
          <span className={plaid && (plaid.remaining ?? 0) <= 2 ? 'text-rose-600 dark:text-rose-400' : ''}>
            {plaid ? slotsRemainingText(plaid.remaining ?? 0) : '—'}
          </span>
        </Tile>
        <Tile label="SnapTrade" hint={snap ? `${fmtInt(snap.used)} used, no lifetime cap` : undefined}>
          {o.snaptrade_enabled ? 'On' : 'Off'}
        </Tile>
        <Tile label="Transactions switch">{o.transactions_enabled ? 'On' : 'Off'}</Tile>
        <Tile label="Users with a connection">{fmtInt(o.users_with_connection)}</Tile>
        <Tile label="Connections">{fmtInt(o.connections_total)}{o.in_progress > 0 && <span className="text-[11px] font-normal text-slate-500"> (+{o.in_progress} in progress)</span>}</Tile>
        <Tile label="Pending provider removals">
          <span className={o.pending_removals > 0 ? 'text-amber-600 dark:text-amber-300' : ''}>{fmtInt(o.pending_removals)}</span>
        </Tile>
        <Tile label="Last successful sync" hint="Any trigger: daily job, manual or webhook">
          <span title={fmtDate(o.last_sync_at)}>{fmtAgo(o.last_sync_at)}</span>
        </Tile>
        <Tile label="Who can connect">
          {o.access.mode ? MODE_LABEL[o.access.mode] : 'Not set'}
          <span className="block text-[10px] font-normal text-slate-400">{o.access.mode ? 'Set by an admin' : defaultRuleText(o.access.default_rule, o.access.env_listed_count)}</span>
        </Tile>
        <Tile label="Per-user lifetime limit">{fmtInt(o.user_default_limit)}</Tile>
      </dl>
      <div className="mt-3">
        <p className="text-[11px] font-medium text-slate-500 dark:text-slate-400">Connections by status</p>
        {statuses.length === 0 ? <p className="mt-1 text-xs text-slate-400">No connections yet.</p> : (
          <ul className="mt-1 flex flex-wrap gap-2">
            {statuses.map(([s, n]) => (
              <li key={s}><StatusPill status={s} label={`${STATUS_LABEL[s] ?? s}: ${fmtInt(n)}`} tone={s === 'active' ? 'ok' : s === 'error' ? 'down' : 'degraded'} /></li>
            ))}
          </ul>
        )}
      </div>
    </Card>
  )
}
