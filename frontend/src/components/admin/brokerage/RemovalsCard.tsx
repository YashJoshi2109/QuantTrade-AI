'use client'

import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Card, CardSkeleton, ErrorBox, StatusPill, TableWrap, td, th, useAdminQuery } from '@/components/admin/AdminUI'
import { adminSend, fmtDate, fmtInt } from '@/lib/admin'
import type { RemovalRow } from '@/lib/adminBrokerage'

const btn = 'rounded-lg border border-slate-200 px-2.5 py-1 text-xs font-medium hover:bg-slate-50 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800'

export default function RemovalsCard({ announce }: { announce: (m: string) => void }) {
  const q = useAdminQuery<{ items: RemovalRow[] }>('/linked/pending-removals')
  const qc = useQueryClient()
  const [busy, setBusy] = useState<string | null>(null)
  const retry = async (r: RemovalRow) => {
    setBusy(r.id)
    try {
      const res = await adminSend<{ cleared: boolean }>('POST', `/linked/pending-removals/${r.id}/retry`)
      announce(res.cleared ? `Removed ${r.provider} item ${r.provider_item_id} at the provider.` : `The provider still refused ${r.provider_item_id}. Attempts went up by one.`)
    } catch (e) {
      announce(e instanceof Error ? e.message : 'Retry failed')
    } finally {
      setBusy(null)
      qc.invalidateQueries({ queryKey: ['admin'] })
    }
  }
  const rows = q.data?.items
  return (
    <Card title="Pending provider removals" subtitle="Items the provider did not remove when a user disconnected. The daily job retries up to 5 a day. To clean one up by hand, remove the item id in the provider’s dashboard.">
      {q.error && <ErrorBox error={q.error} onRetry={() => q.refetch()} />}
      {!rows ? <CardSkeleton rows={2} className="border-0 p-0 shadow-none" /> : rows.length === 0 ? (
        <p className="py-6 text-center text-xs text-slate-400">No pending removals.</p>
      ) : (
        <>
          <div className="hidden md:block">
            <TableWrap>
              <caption className="sr-only">Pending provider removals</caption>
              <thead><tr>{['Provider', 'Provider item id', 'Attempts', 'Last error', 'Created', 'Action'].map((h) => <th scope="col" key={h} className={th}>{h}</th>)}</tr></thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
                {rows.map((r) => (
                  <tr key={r.id}>
                    <td className={td}>{r.provider}</td>
                    <td className={`${td} font-mono`}>{r.provider_item_id}</td>
                    <td className={td}>{fmtInt(r.attempts)} {r.gave_up && <StatusPill tone="down" label="Gave up" />}</td>
                    <td className={td}>{r.last_error_code || '—'}</td>
                    <td className={td}>{fmtDate(r.created_at)}</td>
                    <td className={td}><button className={btn} disabled={busy === r.id} onClick={() => retry(r)} aria-label={`Retry removal of ${r.provider} item ${r.provider_item_id}`}>{busy === r.id ? 'Retrying…' : 'Retry now'}</button></td>
                  </tr>
                ))}
              </tbody>
            </TableWrap>
          </div>
          <ul className="space-y-2 md:hidden" aria-label="Pending provider removals">
            {rows.map((r) => (
              <li key={r.id} className="rounded-xl border border-slate-200 p-3 text-xs dark:border-slate-800">
                <p className="break-all font-mono text-[11px] text-slate-900 dark:text-white">{r.provider_item_id}</p>
                <p className="mt-1 text-slate-500">{r.provider} · {fmtInt(r.attempts)} attempts{r.gave_up ? ' · gave up' : ''} · {r.last_error_code || 'no error code'}</p>
                <p className="text-slate-400">{fmtDate(r.created_at)}</p>
                <button className={`${btn} mt-2`} disabled={busy === r.id} onClick={() => retry(r)} aria-label={`Retry removal of ${r.provider} item ${r.provider_item_id}`}>{busy === r.id ? 'Retrying…' : 'Retry now'}</button>
              </li>
            ))}
          </ul>
        </>
      )}
    </Card>
  )
}
