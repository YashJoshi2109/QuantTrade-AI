'use client'

import { useState } from 'react'
import Link from 'next/link'
import { Landmark } from 'lucide-react'
import { connectionStatus, isLinkedDisabled } from '@/lib/linked'
import { useConnections, useLinkedHoldings } from '@/lib/useLinked'
import ConnectFlow from './ConnectFlow'
import LinkedHoldingsTable from './LinkedHoldingsTable'
import { StatusRegion, linkCls, primaryBtn, secondaryBtn } from './ui'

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
  const attention = conns.filter((c) => c.status !== 'active')
  const status = holdings.isLoading
    ? 'Loading linked accounts'
    : holdings.isError
      ? ''
      : rows.length > 0
        ? `${rows.length} ${rows.length === 1 ? 'holding' : 'holdings'} loaded`
        : ''
  return (
    <section id="linked" aria-label="Linked accounts" aria-busy={holdings.isLoading} className="hud-card scroll-mt-24 p-4 sm:p-5">
      <div className="mb-3 flex items-center justify-between gap-3">
        <h2 className="flex items-center gap-2 text-base font-semibold text-fg-primary">
          <Landmark className="h-4 w-4 text-fg-muted" aria-hidden /> Linked accounts
        </h2>
        {rows.length > 0 && (
          <button type="button" onClick={() => setOpen(true)} className={secondaryBtn}>
            Connect a brokerage
          </button>
        )}
      </div>
      <StatusRegion>{status}</StatusRegion>
      {holdings.isLoading ? (
        <div>
          <span className="sr-only">Loading linked accounts</span>
          <div className="space-y-2" aria-hidden>
            <div className="h-5 w-40 animate-pulse rounded bg-surface-raised" />
            <div className="h-11 w-full animate-pulse rounded bg-surface-raised" />
          </div>
        </div>
      ) : holdings.isError ? (
        <p role="alert" className="text-sm text-red-600 dark:text-red-400">Could not load linked accounts. Try again in a moment.</p>
      ) : rows.length > 0 ? (
        <>
          {attention.length > 0 && (
            <div className="mb-3 flex flex-wrap items-center gap-2">
              {attention.map((c) => (
                <span key={c.id} className="rounded-full border border-line-default px-3 py-1 text-xs text-fg-secondary">
                  <span className="font-medium text-fg-primary">{c.institution_name ?? 'Brokerage'}</span>: <span className={connectionStatus(c.status).tone}>{connectionStatus(c.status).label}</span>
                </span>
              ))}
              <Link href="/settings#brokerage" className={linkCls}>Fix in Settings</Link>
            </div>
          )}
          <LinkedHoldingsTable holdings={rows} layout={layout} asOf={holdings.data?.as_of} />
        </>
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
            <Link href="/settings#brokerage" className={linkCls}>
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
