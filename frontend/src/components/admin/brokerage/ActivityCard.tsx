'use client'

import { Card, CardSkeleton, ErrorBox, useAdminQuery } from '@/components/admin/AdminUI'
import { fmtAgo, fmtDate } from '@/lib/admin'
import { EVENT_LABEL, userLabel, type ActivityRow } from '@/lib/adminBrokerage'

export default function ActivityCard() {
  const q = useAdminQuery<{ items: ActivityRow[] }>('/linked/activity')
  const rows = q.data?.items
  return (
    <Card title="Recent activity" subtitle="The latest 100 connection events and admin actions on this page. Admin actions are also in the Security & Audit log.">
      {q.error && <ErrorBox error={q.error} onRetry={() => q.refetch()} />}
      {!rows ? <CardSkeleton rows={3} className="border-0 p-0 shadow-none" /> : rows.length === 0 ? (
        <p className="py-6 text-center text-xs text-slate-400">No activity recorded yet. Events start with this release.</p>
      ) : (
        <ol className="max-h-96 space-y-3 overflow-y-auto pr-1" aria-label="Recent activity">
          {rows.map((e) => (
            <li key={e.id} className="text-xs">
              <p className="text-slate-800 dark:text-slate-100">
                <span className="font-semibold">{EVENT_LABEL[e.event_type] ?? e.event_type}</span>
                {e.institution_name ? ` · ${e.institution_name}` : ''}
                {e.provider ? ` (${e.provider})` : ''}
                {e.user ? ` · ${userLabel(e.user)}` : ''}
                {e.actor ? ` · by ${userLabel(e.actor)}` : ''}
              </p>
              <p className="text-[10px] text-slate-400">
                {e.detail ? `${e.detail} · ` : ''}<span title={fmtDate(e.created_at)}>{fmtAgo(e.created_at)}</span>
              </p>
            </li>
          ))}
        </ol>
      )}
    </Card>
  )
}
