'use client'

/**
 * Plaid OAuth return page. Bank apps send the user away and back here; Link
 * is re-opened with the saved token and receivedRedirectUri.
 */
import { useEffect, useState } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import PlaidLinkButton from '@/components/linked/PlaidLinkButton'
import { LinkedApiError, clearLinkSession, linkedApi, linkedErrorMessage, readLinkSession, repairSyncMessage, type ErrorAction } from '@/lib/linked'
import { ErrorNotice, StatusRegion, linkCls, primaryBtn } from '@/components/linked/ui'

type Saved = NonNullable<ReturnType<typeof readLinkSession>>

function OAuthReturn() {
  const router = useRouter()
  const [saved, setSaved] = useState<Saved | null | undefined>(undefined)
  const [error, setError] = useState<{ message: string; action: ErrorAction | null } | null>(null)
  const [repairFailed, setRepairFailed] = useState(false)
  const [note, setNote] = useState<string | null>(null)
  // The exchange failed, so the saved link token is spent: never offer to open Link with it again.
  const [spent, setSpent] = useState(false)
  useEffect(() => setSaved(readLinkSession()), [])

  /** Update mode: sync the repaired connection first, so its status is fresh; say so if that fails. */
  const finish = async (connectionId: string | undefined) => {
    clearLinkSession()
    if (connectionId) {
      let message: string | null
      try {
        message = repairSyncMessage(await linkedApi.sync(connectionId))
      } catch (e) {
        message = e instanceof LinkedApiError && e.code ? linkedErrorMessage(e) : repairSyncMessage(e)
      }
      if (message) {
        setError({ message, action: null })
        setRepairFailed(true)
        return
      }
    }
    router.replace('/portfolio#linked')
  }

  const startAgain = () => {
    clearLinkSession()
    router.replace('/settings#brokerage')
  }

  if (saved === undefined) return <div className="p-6"><StatusRegion>Finishing your connection</StatusRegion><p className="text-sm text-fg-muted">Finishing your connection…</p></div>
  if (!saved) {
    return (
      <div className="mx-auto max-w-md p-6">
        <h1 className="text-lg font-semibold text-fg-primary">We lost track of your connection</h1>
        <p className="mt-1 text-sm text-fg-secondary">Your session for this connection expired. Nothing was linked.</p>
        <Link href="/settings#brokerage" className={`${primaryBtn} mt-4`}>
          Start again
        </Link>
      </div>
    )
  }
  return (
    <div className="mx-auto max-w-md p-6">
      <h1 className="text-lg font-semibold text-fg-primary">Finishing your connection</h1>
      <p className="mt-1 text-sm text-fg-secondary">Plaid will reopen to complete the link. Read-only. Informational only, not investment advice.</p>
      {!spent && (
        <div className="mt-4">
          <PlaidLinkButton
            token={saved.token}
            brokerSlug={saved.brokerSlug}
            mode={saved.connectionId ? 'update' : 'new'}
            receivedRedirectUri={window.location.href}
            autoOpen
            onDone={() => void finish(saved.connectionId)}
            onError={(message, action) => { setNote(null); setError({ message, action: action ?? null }) }}
            onNotice={setNote}
            onSpent={() => { clearLinkSession(); setSpent(true) }}
            onTokenExpired={() => { clearLinkSession(); setSaved(null) }}
          />
        </div>
      )}
      <StatusRegion className="mt-3 text-sm text-fg-secondary">{note}</StatusRegion>
      {error && <ErrorNotice message={error.message} action={spent ? (error.action ?? 'start_again') : error.action} onStartAgain={startAgain} returnTo="/settings#brokerage" />}
      {repairFailed && (
        <Link href="/settings#brokerage" className={linkCls}>
          Go to Settings
        </Link>
      )}
    </div>
  )
}

/**
 * Exactly one OAuthReturn is mounted: it auto-opens Link with a one-time token,
 * so a per-breakpoint duplicate (desktop + mobile layouts) would open Link twice.
 */
export default function LinkedOAuthPage() {
  return (
    <main className="min-h-screen bg-surface-base">
      <OAuthReturn />
    </main>
  )
}
