'use client'

import { useState } from 'react'
import Link from 'next/link'
import { Landmark } from 'lucide-react'
import { connectionStatus, isLinkedDisabled } from '@/lib/linked'
import { useConnections, useLinkedHoldings } from '@/lib/useLinked'
import ConnectFlow from './ConnectFlow'
import LinkedHoldingsTable from './LinkedHoldingsTable'

const primaryBtn =
  'inline-flex min-h-11 items-center justify-center gap-1.5 rounded-xl bg-indigo-600 px-4 text-sm font-semibold text-[#fff] transition-colors duration-base ease-standard hover:bg-indigo-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-500'

/**
 * "Linked accounts" section on the Portfolio page. The same component serves
 * desktop (layout="table") and mobile (layout="stacked"). Render it only for
 * signed-in users; it hides itself when the feature is switched off.
 */
export default function LinkedAccountsPanel({ layout = 'table' }: { layout?: 'table' | 'stacked' }) {
  const holdings = useLinkedHoldings()
  const connections = useConnections()
  const [open, setOpen] = useState(false)
  if (isLinkedDisabled(holdings.error)) return null

  const rows = holdings.data?.holdings ?? []
  const conns = connections.data ?? []
  return (
    <section id="linked" aria-label="Linked accounts" aria-busy={holdings.isLoading} className="hud-card scroll-mt-24 p-4 sm:p-5">
      <div className="mb-3 flex items-center justify-between gap-3">
        <h2 className="flex items-center gap-2 text-base font-semibold text-fg-primary">
          <Landmark className="h-4 w-4 text-fg-muted" aria-hidden /> Linked accounts
        </h2>
        {rows.length > 0 && (
          <button type="button" onClick={() => setOpen(true)} className="inline-flex min-h-11 items-center rounded-xl border border-line-default px-3 text-sm font-medium text-fg-secondary hover:bg-surface-raised focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-500">
            Connect a brokerage
          </button>
        )}
      </div>
      {holdings.isLoading ? (
        <div className="space-y-2" aria-hidden>
          <div className="h-5 w-40 animate-pulse rounded bg-surface-raised" />
          <div className="h-11 w-full animate-pulse rounded bg-surface-raised" />
        </div>
      ) : holdings.isError ? (
        <p role="alert" className="text-sm text-red-600 dark:text-red-400">Could not load linked accounts. Try again in a moment.</p>
      ) : rows.length > 0 ? (
        <LinkedHoldingsTable holdings={rows} layout={layout} />
      ) : conns.length > 0 ? (
        <div>
          <ul className="divide-y divide-line-subtle">
            {conns.map((c) => {
              const st = connectionStatus(c.status)
              return (
                <li key={c.id} className="flex flex-wrap items-baseline justify-between gap-2 py-2">
                  <span className="min-w-0 break-words text-sm font-semibold text-fg-primary">{c.institution_name ?? 'Brokerage'}</span>
                  <span className={`text-xs font-medium ${st.tone}`}>{st.label}</span>
                </li>
              )
            })}
          </ul>
          <p className="mt-2 text-sm text-fg-secondary">
            No holdings to show yet.{' '}
            <Link href="/settings#brokerage" className="font-medium text-indigo-600 underline-offset-2 hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-500 dark:text-indigo-400">
              Manage in Settings
            </Link>
          </p>
        </div>
      ) : (
        <div>
          <p className="text-sm text-fg-secondary">
            No linked accounts yet. Connect a brokerage to see your real holdings here, read-only.
          </p>
          <button type="button" onClick={() => setOpen(true)} className={`${primaryBtn} mt-3`}>Connect a brokerage</button>
        </div>
      )}
      <ConnectFlow open={open} onClose={() => setOpen(false)} />
    </section>
  )
}
