'use client'

import { useCallback, useEffect, useMemo, useRef } from 'react'
import { usePlaidLink, type PlaidLinkOnSuccess, type PlaidLinkOnExit } from 'react-plaid-link'
import { useLinkedMutations } from '@/lib/useLinked'
import { linkedErrorAction, linkedErrorMessage, linkedErrorText, type ErrorAction } from '@/lib/linked'
import { primaryBtn } from './ui'

export const PLAID_CLOSED_TEXT = 'Plaid closed before you finished. Open it again when you are ready.'

/**
 * Plaid Link launcher. Mount it only when the flow reaches the Plaid step:
 * usePlaidLink loads Plaid's script on mount, so no other page pays for it.
 *
 * mode "new": exchange the public token (server keeps the access token).
 * mode "update": Fix connection; Plaid re-authenticates the existing item, no exchange.
 */
export default function PlaidLinkButton({
  token,
  brokerSlug,
  mode = 'new',
  receivedRedirectUri,
  autoOpen,
  onDone,
  onError,
  onTokenExpired,
  onNotice,
  onSpent,
}: {
  token: string
  brokerSlug: string
  mode?: 'new' | 'update'
  /** Set on the OAuth return page. */
  receivedRedirectUri?: string
  autoOpen?: boolean
  onDone: (connectionId: string | null) => void
  onError: (message: string, action?: ErrorAction | null) => void
  onTokenExpired?: () => void
  /** A neutral, non-error message (the person closed Plaid). Falls back to onError. */
  onNotice?: (message: string) => void
  /** The exchange failed, so this link token is spent: the caller must discard it. */
  onSpent?: (action: ErrorAction | null) => void
}) {
  const { exchange } = useLinkedMutations()
  // Latest callbacks without changing the memoised Plaid config.
  const cb = useRef({ onDone, onError, onTokenExpired, onNotice, onSpent, exchange: exchange.mutateAsync, mode, brokerSlug })
  cb.current = { onDone, onError, onTokenExpired, onNotice, onSpent, exchange: exchange.mutateAsync, mode, brokerSlug }

  const onSuccess = useCallback<PlaidLinkOnSuccess>(async (publicToken, metadata) => {
    const c = cb.current
    if (c.mode === 'update') {
      c.onDone(null)
      return
    }
    if (!publicToken) {
      c.onError('The connection service did not return a token. Please try again.')
      return
    }
    const inst = metadata?.institution
    if (!inst?.institution_id) {
      c.onError('The connection service did not say which institution you chose. Please try again.')
      return
    }
    try {
      const res = await c.exchange({
        public_token: publicToken,
        institution_id: inst.institution_id,
        institution_name: inst.name ?? null,
        broker_slug: c.brokerSlug,
      })
      c.onDone(res.connection_id)
    } catch (e) {
      const action = linkedErrorAction(e)
      c.onError(linkedErrorMessage(e), action)
      c.onSpent?.(action)
    }
  }, [])

  const button = useRef<HTMLButtonElement>(null)
  const onExit = useCallback<PlaidLinkOnExit>((err) => {
    const c = cb.current
    if (err?.error_code === 'INVALID_LINK_TOKEN') {
      c.onTokenExpired?.()
      return
    }
    // Plaid's own sentence when it has one; closing the window is not an error but needs a way back.
    if (err) c.onError(err.display_message || linkedErrorText('provider_error'))
    else (c.onNotice ?? c.onError)(PLAID_CLOSED_TEXT)
    // The Plaid window took focus with it when it closed.
    button.current?.focus({ preventScroll: true })
  }, [])

  const config = useMemo(
    () => ({ token, onSuccess, onExit, ...(receivedRedirectUri ? { receivedRedirectUri } : {}) }),
    [token, onSuccess, onExit, receivedRedirectUri],
  )
  const { open, ready } = usePlaidLink(config)

  const opened = useRef(false)
  useEffect(() => {
    if (autoOpen && ready && !opened.current) {
      opened.current = true
      open()
    }
  }, [autoOpen, ready, open])

  return (
    <button
      ref={button}
      type="button"
      onClick={() => open()}
      disabled={!ready || exchange.isPending}
      aria-busy={exchange.isPending || undefined}
      className={primaryBtn}
    >
      {exchange.isPending ? 'Connecting…' : 'Continue to Plaid'}
    </button>
  )
}
