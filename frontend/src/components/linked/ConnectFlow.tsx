'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import Link from 'next/link'
import { X } from 'lucide-react'
import { Sheet } from '@/components/ui/DialogSheet'
import { useMediaQuery } from '@/hooks/use-media-query'
import {
  CONSENT_COPY_VERSION, LinkedApiError, clearLinkSession, linkedApi, linkedErrorMessage, repairSyncMessage,
  saveLinkSession, type Broker, type LinkProvider,
} from '@/lib/linked'
import { useBrokers, useLinkedHoldings, useLinkedMutations } from '@/lib/useLinked'
import BrokerPicker from './BrokerPicker'
import ConsentStep from './ConsentStep'
import LinkedHoldingsTable from './LinkedHoldingsTable'
import PlaidLinkButton from './PlaidLinkButton'
import SnapTradePortal from './SnapTradePortal'

type Step = 'pick' | 'consent' | 'plaid' | 'snaptrade' | 'done' | 'unavailable'
/** Fix connection (update mode). The stored slug may be null or "other"; only the id is required. */
export interface FixTarget { connectionId: string; brokerSlug?: string | null }

const secondaryBtn =
  'inline-flex min-h-11 items-center justify-center rounded-xl border border-line-default px-4 text-sm font-medium text-fg-secondary hover:bg-surface-raised focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-500'

function Steps({ onClose, fix }: { onClose: () => void; fix?: FixTarget }) {
  const brokers = useBrokers()
  const { sync } = useLinkedMutations()
  const [repairing, setRepairing] = useState(false)
  const [step, setStep] = useState<Step>(fix ? 'plaid' : 'pick')
  const [slug, setSlug] = useState<string | null>(fix?.brokerSlug ?? null)
  const [provider, setProvider] = useState<LinkProvider>('plaid')
  const [token, setToken] = useState<string | null>(null)
  const [portalUrl, setPortalUrl] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [connectedId, setConnectedId] = useState<string | null>(null)
  const [doneAt, setDoneAt] = useState<number | null>(null)
  // Bumped on every entry to the consent step so it always mounts fresh: unchecked, guard re-armed.
  const [consentRound, setConsentRound] = useState(0)
  const showConsent = () => {
    setConsentRound((n) => n + 1)
    setStep('consent')
  }
  const holdings = useLinkedHoldings(step === 'done', doneAt)
  const connectionId = fix?.connectionId

  /** Ask the server for a Plaid Link token or a SnapTrade portal URL. Throws nothing; routes errors to the UI. */
  const fetchToken = useCallback(async (brokerSlug: string | null): Promise<boolean> => {
    setBusy(true)
    setError(null)
    try {
      const res = await linkedApi.link(brokerSlug, connectionId)
      if (res.provider === 'snaptrade' && res.portal_url) {
        // The portal URL embeds a session token: keep it in memory, never in storage.
        setProvider('snaptrade')
        setPortalUrl(res.portal_url)
        setStep('snaptrade')
        return true
      }
      if (res.provider !== 'plaid' || !res.link_token) {
        setStep('unavailable')
        return false
      }
      saveLinkSession(res.link_token, brokerSlug, connectionId)
      setToken(res.link_token)
      setStep('plaid')
      return true
    } catch (e) {
      if (e instanceof LinkedApiError && e.code === 'consent_required') {
        showConsent()
        return false
      }
      setError(linkedErrorMessage(e))
      return false
    } finally {
      setBusy(false)
    }
  }, [connectionId])

  // Fix connection: skip the picker and ask for an update-mode token once.
  const started = useRef(false)
  useEffect(() => {
    if (fix && !started.current) {
      started.current = true
      void fetchToken(fix.brokerSlug ?? null)
    }
  }, [fix, fetchToken])

  const pick = (b: Broker) => {
    setSlug(b.slug)
    setError(null)
    if (b.provider !== 'plaid' && b.provider !== 'snaptrade') {
      setStep('unavailable')
      return
    }
    setProvider(b.provider)
    showConsent()
  }

  const agree = async () => {
    if (!slug && !fix) return
    setBusy(true)
    setError(null)
    try {
      await linkedApi.consent(provider, CONSENT_COPY_VERSION)
    } catch (e) {
      setError(linkedErrorMessage(e))
      setBusy(false)
      return
    }
    setBusy(false)
    await fetchToken(slug)
  }

  const done = (id: string | null) => {
    clearLinkSession()
    setConnectedId(id ?? connectionId ?? null)
    const target = id ?? connectionId
    if (target && fix) {
      // A repair is only done when the connection syncs again; say so if it does not.
      setRepairing(true)
      sync.mutate(target, {
        onSuccess: (res) => setError(repairSyncMessage(res)),
        onError: (e) => setError(e instanceof LinkedApiError && e.code ? linkedErrorMessage(e) : repairSyncMessage(e)),
        onSettled: () => setRepairing(false),
      })
    }
    setDoneAt(Date.now())
    setStep('done')
  }

  let body
  if (step === 'pick') {
    body = brokers.isLoading ? (
      <p className="text-sm text-fg-muted">Loading brokerages…</p>
    ) : brokers.data ? (
      <BrokerPicker brokers={brokers.data} onPick={pick} />
    ) : (
      <p role="alert" className="text-sm text-red-600 dark:text-red-400">{linkedErrorMessage(brokers.error)}</p>
    )
  } else if (step === 'consent') {
    body = <ConsentStep key={consentRound} provider={provider} busy={busy} onAgree={agree} onBack={fix ? onClose : () => setStep('pick')} />
  } else if (step === 'plaid') {
    body = token && (slug || fix) ? (
      <div>
        <p className="mb-4 text-sm text-fg-secondary">
          {fix ? 'Sign in again to restore this connection.' : 'Plaid opens in a secure window where you sign in to your brokerage. We never see your password.'}
        </p>
        <PlaidLinkButton
          token={token}
          brokerSlug={slug ?? ''}
          mode={fix ? 'update' : 'new'}
          onDone={done}
          onError={setError}
          onTokenExpired={() => void fetchToken(slug)}
        />
      </div>
    ) : (
      <p className="text-sm text-fg-muted">{busy || !error ? 'Preparing secure connection…' : null}</p>
    )
  } else if (step === 'snaptrade') {
    body = portalUrl && (slug || fix) ? (
      <div>
        <p className="mb-4 text-sm text-fg-secondary">
          {fix ? 'Sign in again to restore this connection.' : 'SnapTrade opens in a secure window where you sign in to your brokerage. We never see your password.'}
        </p>
        <SnapTradePortal
          portalUrl={portalUrl}
          brokerSlug={slug ?? ''}
          onDone={done}
          onError={setError}
          onRetry={() => { setError(null); void fetchToken(slug) }}
        />
      </div>
    ) : (
      <p className="text-sm text-fg-muted">{busy || !error ? 'Preparing secure connection…' : null}</p>
    )
  } else if (step === 'unavailable') {
    body = (
      <div>
        <p className="text-sm text-fg-secondary">This broker is not available yet.</p>
        <button type="button" className={`${secondaryBtn} mt-4`} onClick={() => setStep('pick')}>Choose another broker</button>
      </div>
    )
  } else {
    body = (
      <div>
        <p className="text-sm font-medium text-fg-primary">
          {!fix ? 'Connected.' : repairing ? 'Checking the connection…' : error ? 'Signed in again.' : 'Connection restored.'}
        </p>
        {holdings.data && holdings.data.holdings.length > 0 ? (
          <div className="mt-3"><LinkedHoldingsTable holdings={holdings.data.holdings} layout="stacked" /></div>
        ) : (
          <p className="mt-1 text-sm text-fg-muted">We are loading your holdings. This can take a minute.</p>
        )}
        <div className="mt-4 flex flex-wrap gap-2">
          <Link href="/portfolio#linked" onClick={onClose} className={secondaryBtn}>View on Portfolio</Link>
          <button type="button" className={secondaryBtn} onClick={onClose} data-connection={connectedId ?? undefined}>Close</button>
        </div>
      </div>
    )
  }

  return (
    <>
      {body}
      {error && <p role="alert" className="mt-3 text-sm text-red-600 dark:text-red-400">{error}</p>}
    </>
  )
}

/**
 * The one connect flow: broker picker, consent, provider widget, result.
 * Phones get a bottom sheet, md and up a side dialog; both render these same steps.
 */
export default function ConnectFlow({ open, onClose, fix }: { open: boolean; onClose: () => void; fix?: FixTarget }) {
  const wide = useMediaQuery('(min-width: 768px)')
  const title = fix ? 'Fix connection' : 'Connect a brokerage'
  return (
    <Sheet open={open} onClose={onClose} side={wide ? 'right' : 'bottom'} label={title}>
      <div className="flex items-center justify-between gap-3 px-4 pb-2 pt-3">
        <h2 className="text-base font-semibold text-fg-primary">{title}</h2>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close"
          className="flex h-11 w-11 items-center justify-center rounded-full text-fg-secondary hover:bg-surface-raised focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-500"
        >
          <X className="h-5 w-5" />
        </button>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-4 pb-6">
        <p className="mb-3 text-xs text-fg-muted">Read-only. Informational only, not investment advice.</p>
        <Steps onClose={onClose} fix={fix} />
      </div>
    </Sheet>
  )
}
