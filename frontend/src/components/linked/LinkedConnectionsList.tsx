'use client'

import { useEffect, useId, useRef, useState, type KeyboardEvent, type ReactNode } from 'react'
import { DISCONNECT_CONFIRM, connectionStatus, isLinkedDisabled, linkedErrorMessage, type LinkedConnection } from '@/lib/linked'
import { fmtDateTime } from '@/lib/portfolio'
import { useConnections, useLinkedMutations } from '@/lib/useLinked'
import ConnectFlow, { type FixTarget } from './ConnectFlow'
import { StatusRegion, primaryBtn, secondaryBtn } from './ui'

const NEEDS_FIX = new Set(['login_required', 'pending_disconnect'])

function ConfirmPanel({ name, children, cancelRef, onEscape }: { name: string; children: (descId: string) => ReactNode; cancelRef: React.RefObject<HTMLButtonElement | null>; onEscape: () => void }) {
  const descId = useId()
  useEffect(() => cancelRef.current?.focus(), [cancelRef])
  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key === 'Escape') {
      e.stopPropagation()
      onEscape()
    }
  }
  return (
    <div
      role="alertdialog"
      aria-label={`Confirm disconnecting ${name}`}
      aria-describedby={descId}
      onKeyDown={onKeyDown}
      className="mt-3 rounded-xl border border-line-default bg-surface-base p-3"
    >
      {children(descId)}
    </div>
  )
}

interface RowNote { id: string; text: string; error: boolean }

/** Settings "Brokerage" card body: connections, sync, fix, disconnect. */
export default function LinkedConnectionsList() {
  const list = useConnections()
  const { sync, remove } = useLinkedMutations()
  const [flowOpen, setFlowOpen] = useState(false)
  const [fix, setFix] = useState<FixTarget | undefined>()
  const [confirmId, setConfirmId] = useState<string | null>(null)
  const [note, setNote] = useState<RowNote | null>(null)
  const [announce, setAnnounce] = useState('')
  const trigger = useRef<HTMLElement | null>(null)
  const connectBtn = useRef<HTMLButtonElement>(null)
  const cancelRef = useRef<HTMLButtonElement>(null)
  const closeConfirm = (success = false) => {
    setConfirmId(null)
    const el = success ? connectBtn.current : trigger.current
    requestAnimationFrame(() => el?.focus())
  }

  const openFlow = (target?: FixTarget) => { setFix(target); setFlowOpen(true) }

  const nameOf = (c: LinkedConnection) => c.institution_name ?? c.broker_slug ?? 'Brokerage'
  const doSync = (c: LinkedConnection) => {
    setNote(null)
    setAnnounce('')
    sync.mutate(c.id, {
      onSuccess: () => {
        const text = `Synced ${nameOf(c)}.`
        setNote({ id: c.id, text, error: false })
        setAnnounce(text)
      },
      onError: (e) => setNote({ id: c.id, text: linkedErrorMessage(e), error: true }),
    })
  }
  const doRemove = (c: LinkedConnection) => {
    setNote(null)
    remove.mutate(c.id, {
      onSuccess: () => {
        setAnnounce(`Disconnected ${nameOf(c)}.`)
        closeConfirm(true)
      },
      onError: (e) => setNote({ id: c.id, text: linkedErrorMessage(e), error: true }),
    })
  }

  let body: ReactNode
  let status = announce
  if (list.isLoading) {
    status = 'Loading connections'
    body = <p className="text-sm text-fg-muted">Loading connections…</p>
  } else if (isLinkedDisabled(list.error)) {
    body = <p className="text-sm text-fg-muted">Brokerage connections are not available yet.</p>
  } else if (list.isError) {
    body = <p role="alert" className="text-sm text-red-600 dark:text-red-400">Could not load your connections. Try again in a moment.</p>
  } else {
    const rows = list.data ?? []
    body = (
      <>
        <p className="mb-3 text-xs text-fg-muted">Read-only. Informational only, not investment advice.</p>
        {rows.length === 0 ? (
          <p className="mb-3 text-sm text-fg-secondary">No brokerage connected.</p>
        ) : (
          <ul className="mb-4 divide-y divide-line-subtle">
            {rows.map((c) => {
              const st = connectionStatus(c.status)
              const name = nameOf(c)
              const syncing = sync.isPending && sync.variables === c.id
              return (
                <li key={c.id} className="py-3">
                  <div className="flex flex-wrap items-baseline justify-between gap-2">
                    <span className="text-sm font-semibold text-fg-primary">{name}</span>
                    <span className={`text-xs font-medium ${st.tone}`}>{st.label}</span>
                  </div>
                  <p className="mt-0.5 text-xs text-fg-muted">
                    {c.last_synced_at ? `Last synced ${fmtDateTime(c.last_synced_at)}` : 'Not synced yet'}
                  </p>
                  <div className="mt-2 flex flex-wrap gap-2">
                    <button type="button" className={secondaryBtn} disabled={syncing} onClick={() => doSync(c)}>
                      {syncing ? 'Syncing…' : 'Sync now'}
                      <span className="sr-only">{' '}{name}</span>
                    </button>
                    {NEEDS_FIX.has(c.status) && (
                      <button type="button" className={secondaryBtn} onClick={() => openFlow({ brokerSlug: c.broker_slug, connectionId: c.id })}>
                        Fix connection<span className="sr-only">{' '}{name}</span>
                      </button>
                    )}
                    <button type="button" className={secondaryBtn} onClick={(e) => { trigger.current = e.currentTarget; setConfirmId(c.id) }}>
                      Disconnect<span className="sr-only">{' '}{name}</span>
                    </button>
                  </div>
                  {note?.id === c.id && (
                    note.error
                      ? <p role="alert" className="mt-2 text-sm text-red-600 dark:text-red-400">{note.text}</p>
                      : <p className="mt-2 text-sm text-fg-secondary">{note.text}</p>
                  )}
                  {confirmId === c.id && (
                    <ConfirmPanel name={name} cancelRef={cancelRef} onEscape={() => closeConfirm()}>
                      {(descId) => (
                        <>
                          <p id={descId} className="text-sm text-fg-secondary">{DISCONNECT_CONFIRM}</p>
                          <div className="mt-3 flex flex-wrap gap-2">
                            <button
                              type="button"
                              disabled={remove.isPending}
                              onClick={() => doRemove(c)}
                              className="inline-flex min-h-11 items-center justify-center rounded-xl bg-red-700 px-4 text-sm font-semibold text-[#fff] hover:bg-red-800 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-red-500 disabled:opacity-50"
                            >
                              {remove.isPending ? 'Deleting…' : 'Delete data and disconnect'}
                            </button>
                            <button ref={cancelRef} type="button" className={secondaryBtn} onClick={() => closeConfirm()}>Cancel</button>
                          </div>
                        </>
                      )}
                    </ConfirmPanel>
                  )}
                </li>
              )
            })}
          </ul>
        )}
        <button ref={connectBtn} type="button" onClick={() => openFlow()} className={primaryBtn}>
          Connect a brokerage
        </button>
        <ConnectFlow open={flowOpen} onClose={() => setFlowOpen(false)} fix={fix} />
      </>
    )
  }
  return (
    <div>
      <StatusRegion>{status}</StatusRegion>
      {body}
    </div>
  )
}
