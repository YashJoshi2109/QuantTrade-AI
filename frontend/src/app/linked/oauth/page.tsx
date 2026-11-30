'use client'

/**
 * Plaid OAuth return page. Bank apps send the user away and back here; Link
 * is re-opened with the saved token and receivedRedirectUri.
 */
import { useEffect, useState } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import PlaidLinkButton from '@/components/linked/PlaidLinkButton'
import { LinkedApiError, clearLinkSession, linkedApi, linkedErrorMessage, readLinkSession, repairSyncMessage } from '@/lib/linked'

type Saved = NonNullable<ReturnType<typeof readLinkSession>>

function OAuthReturn() {
  const router = useRouter()
  const [saved, setSaved] = useState<Saved | null | undefined>(undefined)
  const [error, setError] = useState<string | null>(null)
  const [repairFailed, setRepairFailed] = useState(false)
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
        setError(message)
        setRepairFailed(true)
        return
      }
    }
    router.replace('/portfolio#linked')
  }

  if (saved === undefined) return <p className="p-6 text-sm text-fg-muted">Finishing your connection…</p>
  if (!saved) {
    return (
      <div className="mx-auto max-w-md p-6">
        <h1 className="text-lg font-semibold text-fg-primary">We lost track of your connection</h1>
        <p className="mt-1 text-sm text-fg-secondary">Your session for this connection expired. Nothing was linked.</p>
        <Link href="/settings#brokerage" className="mt-4 inline-flex min-h-11 items-center rounded-xl bg-indigo-600 px-4 text-sm font-semibold text-[#fff] hover:bg-indigo-500">
          Start again
        </Link>
      </div>
    )
  }
  return (
    <div className="mx-auto max-w-md p-6">
      <h1 className="text-lg font-semibold text-fg-primary">Finishing your connection</h1>
      <p className="mt-1 text-sm text-fg-secondary">Plaid will reopen to complete the link. Read-only. Informational only, not investment advice.</p>
      <div className="mt-4">
        <PlaidLinkButton
          token={saved.token}
          brokerSlug={saved.brokerSlug}
          mode={saved.connectionId ? 'update' : 'new'}
          receivedRedirectUri={window.location.href}
          autoOpen
          onDone={() => void finish(saved.connectionId)}
          onError={setError}
          onTokenExpired={() => { clearLinkSession(); setSaved(null) }}
        />
      </div>
      {error && <p role="alert" className="mt-3 text-sm text-red-600 dark:text-red-400">{error}</p>}
      {repairFailed && (
        <Link href="/settings#brokerage" className="mt-3 inline-flex min-h-11 items-center text-sm font-medium text-indigo-600 hover:underline dark:text-indigo-400">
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
