'use client'

import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import Link from 'next/link'
import { useIsMutating } from '@tanstack/react-query'
import { X } from 'lucide-react'
import { Sheet } from '@/components/ui/DialogSheet'
import { useMediaQuery } from '@/hooks/use-media-query'
import {
  CONSENT_COPY_VERSION, HOLDINGS_POLL_MAX_MS, LinkedApiError, clearLinkSession, linkedApi, linkedErrorAction, linkedErrorMessage,
  repairSyncMessage, saveLinkSession, type Broker, type ErrorAction, type LinkProvider,
} from '@/lib/linked'
import { WRITE_KEY, useBrokers, useLinkedHoldings, useLinkedMutations } from '@/lib/useLinked'
import BrokerPicker from './BrokerPicker'
import ConsentStep from './ConsentStep'
import LinkedHoldingsTable from './LinkedHoldingsTable'
import PlaidLinkButton from './PlaidLinkButton'
import SnapTradePortal from './SnapTradePortal'
import { ErrorNotice, StatusRegion, StepHeading, StickyActions, primaryBtn, secondaryBtn } from './ui'

type Step = 'pick' | 'consent' | 'plaid' | 'snaptrade' | 'done' | 'unavailable'
/** Fix connection (update mode). The stored slug may be null or "other"; only the id is required. */
export interface FixTarget { connectionId: string; brokerSlug?: string | null }

/** How long the sheet stays locked while a request runs before Close and Escape work again. */
export const LOCK_RELEASE_MS = 10_000

interface FlowError { message: string; action: ErrorAction | null }

function Steps({
  onClose,
  fix,
  onLocked,
  onStepKey,
}: {
  onClose: () => void
  fix?: FixTarget
  onLocked: (locked: boolean) => void
  onStepKey: (key: string) => void
}) {
  const brokers = useBrokers()
  const { sync } = useLinkedMutations()
  const writing = useIsMutating({ mutationKey: WRITE_KEY }) > 0
  const [repairing, setRepairing] = useState(false)
  const [step, setStep] = useState<Step>(fix ? 'plaid' : 'pick')
  const [slug, setSlug] = useState<string | null>(fix?.brokerSlug ?? null)
  const [provider, setProvider] = useState<LinkProvider>('plaid')
  const [token, setToken] = useState<string | null>(null)
  const [portalUrl, setPortalUrl] = useState<string | null>(null)
  const [error, setError] = useState<FlowError | null>(null)
  // A neutral note (not an error): the person closed Plaid. Announced politely.
  const [note, setNote] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [connectedId, setConnectedId] = useState<string | null>(null)
  const [doneAt, setDoneAt] = useState<number | null>(null)
  const [slow, setSlow] = useState(false)
  // Bumped on every entry to the consent step so it always mounts fresh: unchecked, guard re-armed.
  const [consentRound, setConsentRound] = useState(0)
  const showConsent = () => {
    setConsentRound((n) => n + 1)
    setStep('consent')
  }
  const holdings = useLinkedHoldings(step === 'done', doneAt)
  const connectionId = fix?.connectionId

  // False once this flow has closed. A late callback (an exchange that fails or
  // succeeds after the sheet was closed) must not touch state, the saved link
  // session or the network: a newer flow may own them now.
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])

  const fail = (message: string, action: ErrorAction | null = null) => {
    if (!alive.current) return
    setNote(null)
    setError({ message, action })
  }
  const failFrom = (e: unknown) => fail(linkedErrorMessage(e), linkedErrorAction(e))

  // The sheet must not close from a backdrop press or Escape while a request is running,
  // and a press just after a step change belongs to the gesture that caused the change.
  useEffect(() => {
    onLocked(busy || writing)
    return () => onLocked(false)
  }, [busy, writing, onLocked])
  useEffect(() => onStepKey(`${step}:${consentRound}`), [step, consentRound, onStepKey])

  /** Ask the server for a Plaid Link token or a SnapTrade portal URL. Throws nothing; routes errors to the UI. */
  const requestToken = useCallback(async (brokerSlug: string | null, keepError = false): Promise<boolean> => {
    if (!alive.current) return false
    if (!keepError) setError(null)
    setNote(null)
    try {
      const res = await linkedApi.link(brokerSlug, connectionId)
      if (!alive.current) return false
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
      if (!alive.current) return false
      if (e instanceof LinkedApiError && e.code === 'consent_required') {
        setConsentRound((n) => n + 1)
        setStep('consent')
        return false
      }
      setError({ message: linkedErrorMessage(e), action: linkedErrorAction(e) })
      return false
    }
  }, [connectionId])

  const fetchToken = useCallback(async (brokerSlug: string | null, keepError = false): Promise<boolean> => {
    setBusy(true)
    try {
      return await requestToken(brokerSlug, keepError)
    } finally {
      setBusy(false)
    }
  }, [requestToken])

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

  /** Consent, then the link token, as one busy period so the button never looks idle in between. */
  const agree = async () => {
    if (!slug && !fix) return
    setBusy(true)
    setError(null)
    try {
      try {
        await linkedApi.consent(provider, CONSENT_COPY_VERSION)
      } catch (e) {
        failFrom(e)
        return
      }
      await requestToken(slug)
    } finally {
      setBusy(false)
    }
  }

  const back = () => {
    setError(null)
    if (fix) onClose()
    else setStep('pick')
  }

  /** A spent token is never reused: forget it and begin again from the picker. */
  const startAgain = () => {
    clearLinkSession()
    setToken(null)
    setPortalUrl(null)
    setError(null)
    if (fix) onClose()
    else setStep('pick')
  }

  /**
   * The exchange failed, so this link token is spent: forget it. Recoverable
   * failures get a fresh token automatically (the message stays); the ones with
   * their own next step (start again, sign in, settings) wait for that choice.
   */
  const tokenSpent = (action: ErrorAction | null) => {
    if (!alive.current) return
    clearLinkSession()
    setToken(null)
    if (!action) void fetchToken(slug, true)
  }

  const done = (id: string | null) => {
    if (!alive.current) return // the connection saved server-side; the query invalidation shows it
    clearLinkSession()
    setConnectedId(id ?? connectionId ?? null)
    setError(null)
    const target = id ?? connectionId
    if (target && fix) {
      // A repair is only done when the connection syncs again; say so if it does not.
      setRepairing(true)
      sync.mutate(target, {
        onSuccess: (res) => {
          const m = repairSyncMessage(res)
          if (m) fail(m)
        },
        onError: (e) => fail(e instanceof LinkedApiError && e.code ? linkedErrorMessage(e) : (repairSyncMessage(e) ?? linkedErrorMessage(e))),
        onSettled: () => setRepairing(false),
      })
    }
    setSlow(false)
    setDoneAt(Date.now())
    setStep('done')
  }

  // Holdings are polled for a minute after connecting; after that say it is taking a while.
  useEffect(() => {
    if (step !== 'done') return
    const t = setTimeout(() => setSlow(true), HOLDINGS_POLL_MAX_MS)
    return () => clearTimeout(t)
  }, [step, doneAt])

  const notice = error ? <ErrorNotice message={error.message} action={error.action} onStartAgain={startAgain} /> : null
  const preparing = (step === 'plaid' || step === 'snaptrade') && !(step === 'plaid' ? token : portalUrl)
  const tokenFailed = preparing && !busy && !!error && !error.action
  const retry = (
    <button type="button" className={secondaryBtn} onClick={() => void fetchToken(slug)}>Try again</button>
  )

  let heading = ''
  let content: ReactNode = null
  let actions: ReactNode = null
  let status = ''
  if (step === 'pick') {
    heading = 'Choose your brokerage'
    if (brokers.isLoading) {
      status = 'Loading brokerages'
      content = <p className="text-sm text-fg-muted">Loading brokerages…</p>
    } else if (brokers.data) {
      content = <BrokerPicker brokers={brokers.data} onPick={pick} />
    } else {
      content = (
        <div>
          <p role="alert" className="text-sm text-red-600 dark:text-red-400">{linkedErrorMessage(brokers.error)}</p>
          <button type="button" className={`${secondaryBtn} mt-2`} onClick={() => void brokers.refetch()}>Retry</button>
        </div>
      )
    }
  } else if (step === 'consent') {
    // ConsentStep brings its own heading and actions.
  } else if (step === 'plaid' || step === 'snaptrade') {
    const name = step === 'plaid' ? 'Plaid' : 'SnapTrade'
    heading = `Connect with ${name}`
    if (preparing) {
      status = busy ? 'Preparing secure connection' : ''
      content = <p className="text-sm text-fg-muted">{busy || !error ? 'Preparing secure connection…' : null}</p>
      if (tokenFailed) actions = retry
    } else {
      const intro = (
        <p className="mb-4 text-sm text-fg-secondary">
          {fix ? 'Sign in again to restore this connection.' : `${name} opens in a secure window where you sign in to your brokerage. We never see your password.`}
        </p>
      )
      if (step === 'plaid') {
        content = intro
        actions = (
          <PlaidLinkButton
            token={token as string}
            brokerSlug={slug ?? ''}
            mode={fix ? 'update' : 'new'}
            onDone={done}
            onError={fail}
            onTokenExpired={() => void fetchToken(slug)}
            onNotice={(m) => { if (alive.current) setNote(m) }}
            onSpent={tokenSpent}
          />
        )
      } else {
        content = (
          <div>
            {intro}
            <SnapTradePortal
              portalUrl={portalUrl as string}
              brokerSlug={slug ?? ''}
              onDone={done}
              onError={fail}
              onRetry={() => { setError(null); void fetchToken(slug) }}
            />
          </div>
        )
      }
    }
  } else if (step === 'unavailable') {
    heading = 'Not available yet'
    content = <p className="text-sm text-fg-secondary">This broker is not available yet.</p>
    actions = <button type="button" className={secondaryBtn} onClick={() => setStep('pick')}>Choose another broker</button>
  } else {
    heading = !fix ? 'Connected' : repairing ? 'Checking the connection…' : error ? 'Signed in again.' : 'Connection restored.'
    status = repairing ? 'Checking the connection' : fix ? (error ? 'Signed in again' : 'Connection restored') : 'Brokerage connected'
    const rows = holdings.data?.holdings ?? []
    content = rows.length > 0 ? (
      <LinkedHoldingsTable holdings={rows} layout="stacked" asOf={holdings.data?.as_of} />
    ) : (
      <p className="text-sm text-fg-muted">
        {slow
          ? 'Your holdings are taking longer than usual. They will appear on Portfolio when ready.'
          : 'We are loading your holdings. This can take a minute.'}
      </p>
    )
    actions = (
      <>
        <Link href="/portfolio#linked" onClick={onClose} className={primaryBtn}>View on Portfolio</Link>
        <button type="button" className={secondaryBtn} onClick={onClose} data-connection={connectedId ?? undefined}>Close</button>
      </>
    )
  }

  if (step === 'consent') {
    return (
      <>
        <StatusRegion>{status}</StatusRegion>
        <ConsentStep key={consentRound} provider={provider} busy={busy} onAgree={agree} onBack={back} notice={notice} />
      </>
    )
  }
  return (
    <>
      <StatusRegion>{status}</StatusRegion>
      <div className="flex flex-1 flex-col">
        <StepHeading key={`${step}:${consentRound}`}>{heading}</StepHeading>
        {content}
        <StatusRegion className="mt-3 text-sm text-fg-secondary">{note}</StatusRegion>
        {notice}
        {actions && <StickyActions>{actions}</StickyActions>}
      </div>
    </>
  )
}

/**
 * The one connect flow: broker picker, consent, provider widget, result.
 * Phones get a bottom sheet, md and up a side dialog; both render these same steps.
 */
export default function ConnectFlow({ open, onClose, fix }: { open: boolean; onClose: () => void; fix?: FixTarget }) {
  const wide = useMediaQuery('(min-width: 768px)')
  const [locked, setLocked] = useState(false)
  // A request that never settles must not trap the person: after a while Close and Escape work again.
  const [released, setReleased] = useState(false)
  useEffect(() => {
    setReleased(false)
    if (!locked) return
    const t = setTimeout(() => setReleased(true), LOCK_RELEASE_MS)
    return () => clearTimeout(t)
  }, [locked])
  const closeBlocked = locked && !released
  const [stepKey, setStepKey] = useState('start')
  const title = fix ? 'Fix connection' : 'Connect a brokerage'
  return (
    <Sheet
      open={open}
      onClose={onClose}
      side={wide ? 'right' : 'bottom'}
      label={title}
      // Phones: one fixed height for every step, so a step change never moves the sheet edge under the pointer.
      className={wide ? undefined : 'h-[88dvh]'}
      dismissible={!locked}
      escapable={released}
      backdropGuardKey={stepKey}
    >
      <div className="flex items-center justify-between gap-3 px-4 pb-2 pt-3">
        <h2 className="text-base font-semibold text-fg-primary">{title}</h2>
        <button
          type="button"
          onClick={() => { if (!closeBlocked) onClose() }}
          aria-disabled={closeBlocked || undefined}
          aria-label="Close"
          className="flex h-11 w-11 items-center justify-center rounded-full text-fg-secondary hover:bg-surface-raised focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-500 aria-disabled:opacity-50"
        >
          <X className="h-5 w-5" />
        </button>
      </div>
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto px-4">
        <p className="mb-3 text-xs text-fg-muted">Read-only. Informational only, not investment advice.</p>
        <Steps onClose={onClose} fix={fix} onLocked={setLocked} onStepKey={setStepKey} />
      </div>
    </Sheet>
  )
}
