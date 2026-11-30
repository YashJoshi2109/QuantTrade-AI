'use client'

import { useEffect, useRef, useState } from 'react'
import { DISCONNECT_CONFIRM, isLinkedDisabled, linkedErrorMessage, type LinkedConnection } from '@/lib/linked'
import { fmtDate } from '@/lib/portfolio'
import { useConnections, useLinkedMutations } from '@/lib/useLinked'
import ConnectFlow, { type FixTarget } from './ConnectFlow'

const STATUS_TEXT: Record<string, { label: string; tone: string }> = {
  active: { label: 'Connected', tone: 'text-emerald-700 dark:text-emerald-400' },
  login_required: { label: 'Sign-in needed', tone: 'text-amber-700 dark:text-amber-400' },
  pending_disconnect: { label: 'Expiring soon', tone: 'text-amber-700 dark:text-amber-400' },
  error: { label: 'Sync problem', tone: 'text-red-600 dark:text-red-400' },
}
const NEEDS_FIX = new Set(['login_required', 'pending_disconnect'])

const btn =
  'inline-flex min-h-11 items-center justify-center rounded-xl border border-line-default px-3 text-sm font-medium text-fg-secondary transition-colors duration-base ease-standard hover:bg-surface-raised hover:text-fg-primary focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-500 disabled:opacity-50'

function ConfirmPanel({ name, children }: { name: string; children: React.ReactNode }) {
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => ref.current?.focus(), [])
  return (
    <div ref={ref} tabIndex={-1} role="alertdialog" aria-label={`Confirm disconnecting ${name}`} className="mt-3 rounded-xl border border-line-default bg-surface-base p-3 outline-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-500">
      {children}
    </div>
  )
}

/** Settings "Brokerage" card body: connections, sync, fix, disconnect. */
export default function LinkedConnectionsList() {
  const list = useConnections()
  const { sync, remove } = useLinkedMutations()
  const [flowOpen, setFlowOpen] = useState(false)
  const [fix, setFix] = useState<FixTarget | undefined>()
  const [confirmId, setConfirmId] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)
  const trigger = useRef<HTMLElement | null>(null)
  const connectBtn = useRef<HTMLButtonElement>(null)
  const closeConfirm = (success = false) => {
    setConfirmId(null)
    const el = success ? connectBtn.current : trigger.current
    requestAnimationFrame(() => el?.focus())
  }

  const openFlow = (target?: FixTarget) => { setFix(target); setFlowOpen(true) }

  const doSync = (c: LinkedConnection) => {
    setMessage(null)
    sync.mutate(c.id, { onError: (e) => setMessage(linkedErrorMessage(e)) })
  }
  const doRemove = (c: LinkedConnection) => {
    setMessage(null)
    remove.mutate(c.id, {
      onSuccess: () => closeConfirm(true),
      onError: (e) => setMessage(linkedErrorMessage(e)),
    })
  }

  if (list.isLoading) return <p className="text-sm text-fg-muted">Loading connections…</p>
  if (isLinkedDisabled(list.error)) return <p className="text-sm text-fg-muted">Brokerage connections are not available yet.</p>
  if (list.isError) return <p role="alert" className="text-sm text-red-600 dark:text-red-400">Could not load your connections. Try again in a moment.</p>

  const rows = list.data ?? []
  return (
    <div>
      <p className="mb-3 text-xs text-fg-muted">Read-only. Informational only, not investment advice.</p>
      {rows.length === 0 ? (
        <p className="mb-3 text-sm text-fg-secondary">No brokerage connected.</p>
      ) : (
        <ul className="mb-4 divide-y divide-line-subtle">
          {rows.map((c) => {
            const st = STATUS_TEXT[c.status] ?? { label: c.status, tone: 'text-fg-secondary' }
            const name = c.institution_name ?? c.broker_slug ?? 'Brokerage'
            const syncing = sync.isPending && sync.variables === c.id
            return (
              <li key={c.id} className="py-3">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                  <span className="text-sm font-semibold text-fg-primary">{name}</span>
                  <span className={`text-xs font-medium ${st.tone}`}>{st.label}</span>
                </div>
                <p className="mt-0.5 text-xs text-fg-muted">
                  {c.last_synced_at ? `Last synced ${fmtDate(c.last_synced_at)}` : 'Not synced yet'}
                </p>
                <div className="mt-2 flex flex-wrap gap-2">
                  <button type="button" className={btn} disabled={syncing} onClick={() => doSync(c)} aria-label={`Sync ${name} now`}>
                    {syncing ? 'Syncing…' : 'Sync now'}
                  </button>
                  {NEEDS_FIX.has(c.status) && c.broker_slug && (
                    <button type="button" className={btn} onClick={() => openFlow({ brokerSlug: c.broker_slug as string, connectionId: c.id })} aria-label={`Fix connection for ${name}`}>
                      Fix connection
                    </button>
                  )}
                  <button type="button" className={btn} onClick={(e) => { trigger.current = e.currentTarget; setConfirmId(c.id) }} aria-label={`Disconnect ${name}`}>
                    Disconnect
                  </button>
                </div>
                {confirmId === c.id && (
                  <ConfirmPanel name={name}>
                    <p className="text-sm text-fg-secondary">{DISCONNECT_CONFIRM}</p>
                    <div className="mt-3 flex flex-wrap gap-2">
                      <button
                        type="button"
                        disabled={remove.isPending}
                        onClick={() => doRemove(c)}
                        className="inline-flex min-h-11 items-center justify-center rounded-xl bg-red-600 px-4 text-sm font-semibold text-[#fff] hover:bg-red-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-red-500 disabled:opacity-50"
                      >
                        {remove.isPending ? 'Deleting…' : 'Delete data and disconnect'}
                      </button>
                      <button type="button" className={btn} onClick={() => closeConfirm()}>Cancel</button>
                    </div>
                  </ConfirmPanel>
                )}
              </li>
            )
          })}
        </ul>
      )}
      {message && <p role="alert" className="mb-3 text-sm text-red-600 dark:text-red-400">{message}</p>}
      <button
        ref={connectBtn}
        type="button"
        onClick={() => openFlow()}
        className="inline-flex min-h-11 items-center justify-center rounded-xl bg-indigo-600 px-4 text-sm font-semibold text-[#fff] transition-colors duration-base ease-standard hover:bg-indigo-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-500"
      >
        Connect a brokerage
      </button>
      <ConnectFlow open={flowOpen} onClose={() => setFlowOpen(false)} fix={fix} />
    </div>
  )
}
