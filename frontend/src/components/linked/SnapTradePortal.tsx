'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import dynamic from 'next/dynamic'
import { useLinkedMutations } from '@/lib/useLinked'
import { linkedErrorMessage } from '@/lib/linked'

/**
 * snaptrade-react ships no "use client" directive and pulls in antd, so it is
 * loaded only here, on the client, when the flow reaches this step. Nothing
 * else may import it.
 */
const SnapTradeReact = dynamic(() => import('snaptrade-react').then((m) => m.SnapTradeReact), {
  ssr: false,
  loading: () => <p className="text-sm text-fg-muted">Preparing secure connection…</p>,
})

const RETRY_TEXT = 'The SnapTrade window was closed before the connection finished. Try again when you are ready.'
const FAIL_TEXT = 'SnapTrade could not connect that account. Please try again.'

const primaryBtn =
  'inline-flex min-h-11 items-center justify-center rounded-xl bg-indigo-600 px-5 text-sm font-semibold text-[#fff] transition-colors duration-base ease-standard hover:bg-indigo-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-500 disabled:opacity-50'

/**
 * SnapTrade connection portal launcher. The portal URL embeds a short-lived
 * session token, so it is kept in memory only (never storage, never logged).
 * On SUCCESS the server checks that the authorization belongs to this user
 * before it stores anything; the client sends only the id and the broker.
 */
export default function SnapTradePortal({
  portalUrl,
  brokerSlug,
  onDone,
  onError,
  onRetry,
}: {
  portalUrl: string
  brokerSlug: string
  onDone: (connectionId: string | null) => void
  onError: (message: string) => void
  /** Ask the server for a fresh portal URL (the old one lasts five minutes). */
  onRetry: () => void
}) {
  const { snaptradeComplete } = useLinkedMutations()
  const [open, setOpen] = useState(true)
  const [saving, setSaving] = useState(false)
  const finished = useRef(false)
  const cb = useRef({ onDone, onError, brokerSlug, complete: snaptradeComplete.mutateAsync })
  cb.current = { onDone, onError, brokerSlug, complete: snaptradeComplete.mutateAsync }

  // A new URL (after Try again) reopens the portal for another attempt.
  useEffect(() => {
    finished.current = false
    setOpen(true)
  }, [portalUrl])

  const onSuccess = useCallback(async (authorizationId: string) => {
    const c = cb.current
    if (finished.current) return
    finished.current = true
    setOpen(false)
    if (!authorizationId || authorizationId === 'SUCCESS') {
      c.onError(FAIL_TEXT)
      return
    }
    setSaving(true)
    try {
      const res = await c.complete({ authorization_id: authorizationId, broker_slug: c.brokerSlug })
      c.onDone(res.connection_id)
    } catch (e) {
      c.onError(linkedErrorMessage(e))
    } finally {
      setSaving(false)
    }
  }, [])

  const onPortalError = useCallback(() => {
    if (finished.current) return
    finished.current = true
    setOpen(false)
    cb.current.onError(FAIL_TEXT)
  }, [])

  // CLOSED, CLOSE_MODAL and ABANDONED all end here. After a success they are noise.
  const onExit = useCallback(() => {
    if (finished.current) return
    finished.current = true
    setOpen(false)
    cb.current.onError(RETRY_TEXT)
  }, [])

  const close = useCallback(() => {
    if (!finished.current) onExit()
    setOpen(false)
  }, [onExit])

  return (
    <div>
      <SnapTradeReact
        loginLink={portalUrl}
        isOpen={open}
        close={close}
        onSuccess={onSuccess}
        onError={onPortalError}
        onExit={onExit}
        contentLabel="Connect your brokerage with SnapTrade"
      />
      {saving ? (
        <p role="status" className="text-sm text-fg-muted">Connecting…</p>
      ) : (
        !open && (
          <button type="button" className={primaryBtn} onClick={onRetry}>
            Try again
          </button>
        )
      )}
    </div>
  )
}
